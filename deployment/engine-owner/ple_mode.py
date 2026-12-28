"""Fixed source PLE declarations; bounded streaming and no retained log lines."""
import re

N = rb"[0-9]+"
F = rb"[0-9]+\.[0-9]"
PREFIX = b"strata generate: "
DIRECT = re.compile(PREFIX + rb"PLE direct read probe: " + N + rb" rows/s \(fine\)")
RESIDENT = re.compile(PREFIX + rb"--ple-io (ram|mmap \(unlocked, STRATA_HALO_Q4=1\)) chosen by the residency policy \(the table is "
    + F + rb" GiB, the expert arena still to fill " + F + rb" GiB and " + F
    + rb" GiB of RAM is available; STRATA_PLE_AUTO_RAM=0 keeps the direct reads, --ple-io direct forces them\)")
MMAP = re.compile(PREFIX + rb"--ple-io direct measures slow here \(" + N + rb" rows/s, about " + N
    + rb" MB/s of random 4 KiB reads\): using --ple-io mmap instead \(the OS file cache holds the pages; "
      rb"--ple-io direct forces the old mode, --ple-io ram keeps the table in RAM\)")
WARN = re.compile(PREFIX + rb"WARNING: --ple-io direct measures slow here \(" + N + rb" rows/s, about " + N
    + rb" MB/s of random 4 KiB reads\): a prompt can spend minutes reading layer 1 and trip the "
      rb"stall watchdog \(#1425, #1629\)\. --ple-io mmap was 40-100x faster on some DRAM-less NVMe drives but 7x slower on a SATA SSD \(#2040\), so it is not chosen for you; "
      rb"--ple-io ram needs the RAM for the table(?: \(kept direct: pass --ple-io mmap or --ple-io ram to change it; in a config file's \"args\" they are two entries: \"--ple-io\", \"mmap\"\))?")


class PleMode:
    def __init__(self):
        self.pending = b""
        self.commit=[]
        self.slow=False
        self.discard = False
        self.count = 0
        self.mode = None
        self.invalid = False
        self.overlong = False

    def feed(self, data):
        for piece_index, piece in enumerate(data.split(b"\n")):
            if not self.discard:
                if len(self.pending) + len(piece) > 2048:
                    self.discard, self.pending = True, b""
                    self.overlong = True
                else:
                    self.pending += piece
            if piece_index < data.count(b"\n"):
                line = self.pending.removesuffix(b"\r")
                if b"commit limit" in line.lower() and len(self.commit)<4:
                    self.commit.append(("planned" if b"this run plans" in line else
                        "share" if b"the share needs" in line else "other",
                        [x.decode() for x in re.findall(rb"([0-9]{1,5}\.[0-9]{1,2}) GiB",line)[:6]]))
                if WARN.fullmatch(line):self.slow=True
                match = RESIDENT.fullmatch(line)
                found = ("ram" if match[1] == b"ram" else "mmap") if match else (
                    "direct" if DIRECT.fullmatch(line) or WARN.fullmatch(line) else
                    "mmap" if MMAP.fullmatch(line) else None)
                relevant = (line.startswith(PREFIX + b"--ple-io ") or
                            line.startswith(PREFIX + b"WARNING: --ple-io direct measures") or
                            line.startswith(PREFIX + b"PLE direct read probe:"))
                if relevant and not found:
                    self.invalid = True
                if found and not self.discard:
                    self.count += 1
                    self.mode = found
                self.pending, self.discard = b"", False

    def result(self):
        return self.mode if self.count == 1 and not self.invalid and not self.discard and not self.overlong and not self.pending else "unconfirmed"

    def receipt(self):
        return dict(mode=self.result(),count=self.count,invalid=self.invalid,slow=self.slow,
                    overlong=self.overlong,partial=bool(self.pending),commit=[list(x) for x in self.commit])

