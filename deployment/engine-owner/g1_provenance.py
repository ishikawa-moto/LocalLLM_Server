"""One G1 acquisition owns pinned inputs until observer and attempt cleanup."""
from contextlib import ExitStack
from pathlib import Path
from os import getpid
import helper_wiring as w

ROOT=Path(__file__).absolute().parent
images=w.integration.fixed('g1_held_runtime', w.integration.INV/'r32-pins/images.py',
    '9e473428514b8f77a09951fcfea9c81d491523ee5f251f94112bac42f783fec7')
modules=w.integration.fixed('g1_loaded_runtime', w.integration.INV/'r49/windows_modules.py',
    '38ee4c5231870ba7ddec8cc8e8625eabbfe282e12b827f8dd6f7abd99fbd1d7e')
CHILD_PINS={'owned_attempt56.py': '27bc4f7c2ae7071b8172e1ac80c035cb6ebcc5c3deb6303dd514e2f710f6f084', 'bridge54.py': 'efb5aaf40da727a6ce17ec3d04b33b2a21e307b1ab6a45027d20d69ec8119724', 'g1_child.py': 'c7c554d98134536197e5a77d92583e01f1049f308c9c13a51b44d785acfa01ff', 'g1_control.py': '4aed850fd27e5631e149dc43afac45e05762207598e0fd8304d26fb2bcedbbd3', 'g1_limits.py': '4bb56fa32e4074e496a3f44cf711652bd78bd89c9cd389f861514de9e55ce143', 'g1_windows.py': '52c63d8f62690d472242fb2e40e99f0befa02484fdbeec29f81571cba7b21826', 'helper_completion.py': 'b93cea3a11e4f24b907d5cbfe85cbe90f01204d37a6ecc17105197a0cdcbaa9f', 'helper_wiring.py': '4ad3999450c82c162980eaef4e1f7aa6a683751b65f33ece324bfd53a166cc9e', 'offline_owner.py': 'd9b01d1df1adcfdf4c746cee74b7126abbcb9f337e24e24607df2d3fcff249d0', 'preparation.py': 'a7aecdc048f775b85640d88d49a5428b26d786cc2f007f384eb779e97b11e2c2'}

class Observation:
    def __init__(self, bound):
        self.bound=bound
        self.operation=bound.binding
        self.parent=bound.parent_process
        self.stack=ExitStack()
        self.stage='new'
        self.released=False

    def check(self):
        b=self.bound
        b.guard.check(b.phases.first)
        if (self.operation is not b.binding or self.parent is not b.parent_process
                or self.images.check() is not True):
            raise ValueError('G1_CUSTODY')
        return w._original_image_and_owner(b.record,self.parent,parent=True)

    def parent_check(self):
        modules.inspect(self.api,self.parent,getpid(),self.images.parent_paths,self.check)

    def before_claim(self):
        if self.stage!='new':raise ValueError('G1_OBSERVATION_SPENT')
        self.stage='checking'
        if self.bound.bootstrap_sha256!=CHILD_PINS['g1_child.py']:
            raise ValueError('G1_CHILD_PIN')
        for name,digest in CHILD_PINS.items():
            w.r3.pin(self.stack,w.integration.INV/'r224-child'/name,digest)
        w.r3.pin(self.stack,w.bridge.child23.HERE/'pair_tls.py',w.bridge.child23.CORE_PIN)
        self.images=images.HeldImages(self.stack,w)
        self.api=modules.WindowsModules()
        self.parent_check()
        self.bound.guard.check(self.bound.phases.first)
        self.stage='parent'

    def before_resume(self,owned):
        if self.stage!='parent':raise ValueError('G1_RESUME_ORDER')
        self.stage='checking'
        b=self.bound
        b._check_original(owned,before_resume=True)
        self.parent_check()
        n=owned.native
        self.handles=(n.process,n.thread,n.job)
        self.pid=b._original.api.pid(n.process)
        if not self.pid or self.pid==getpid():raise ValueError('G1_CHILD_PID')
        b.guard.check(b.phases.first)
        self.stage='suspended'

    def before_go(self,owned):
        if self.stage!='suspended':raise ValueError('G1_GO_ORDER')
        self.stage='checking'
        b=self.bound
        def current():
            b._check_original(owned)
            n=owned.native
            return (all(a is v for a,v in zip(self.handles,(n.process,n.thread,n.job)))
                    and b._original.api.pid(n.process)==self.pid and self.check())
        self.parent_check()
        modules.inspect(self.api,self.handles[0],self.pid,self.images.child_paths,current)
        b.guard.check(b.phases.first)
        self.stage='observed'
        return True

    def release(self):
        if self.released or self.stage=='closing':raise ValueError('G1_RELEASE_SPENT')
        self.stage='closing'
        self.stack.close()
        self.released=True
        self.stage='closed'

