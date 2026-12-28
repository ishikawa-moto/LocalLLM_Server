using Microsoft.Data.Sqlite;
using System.Text.Json;

namespace LocalBrain.ClientHost.AgentV2;

internal sealed record WorkspaceWriterSettings(string Root, string Registry)
{
    internal void Validate()
    {
        if (!OperatingSystem.IsWindows() || !Path.IsPathFullyQualified(Root) ||
            !Path.IsPathFullyQualified(Registry) || !Directory.Exists(Root) ||
            !File.Exists(Registry) || CanonicalStore.Within(Root, Registry))
            throw new InvalidDataException("Workspace writer registry must be pre-provisioned outside the writable root");
        CanonicalStore.GuardPath(Root);
        CanonicalStore.GuardPath(Registry);
    }
}

internal sealed class WorkspaceWriter : IDisposable
{
    private const long ApplicationId = 0x4c42574c;
    private const string Table = "CREATE TABLE workspace_owner (slot INTEGER PRIMARY KEY CHECK(slot=1), token TEXT NOT NULL UNIQUE, owner TEXT NOT NULL) STRICT";
    private static WorkspaceWriterSettings? settings;
    private readonly SqliteConnection db;
    private readonly FileStream file;
    private readonly string token;
    private readonly string owner;
    private bool disposed;

    private WorkspaceWriter(SqliteConnection db, FileStream file, string token, string owner) =>
        (this.db, this.file, this.token, this.owner) = (db, file, token, owner);

    internal static void Configure(WorkspaceWriterSettings? value)
    {
        value?.Validate();
        settings = value;
    }

    internal static WorkspaceWriter? Enter(string root, string route)
    {
        var policy = settings;
        if (policy is null) return null;
        policy.Validate();
        CanonicalStore.GuardPath(root);
        if (!CanonicalStore.Within(policy.Root, root))
            throw new UnauthorizedAccessException("Workspace is outside the configured deployment writer scope");
        var connection = new SqliteConnection(new SqliteConnectionStringBuilder {
            DataSource = policy.Registry, Mode = SqliteOpenMode.ReadWrite, Pooling = false, DefaultTimeout = 1
        }.ToString());
        var token = Guid.NewGuid().ToString("D");
        var owner = JsonSerializer.Serialize(new { route, root = Path.GetFullPath(root), process = Environment.ProcessId });
        var file = new FileStream(policy.Registry, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        var writer = new WorkspaceWriter(connection, file, token, owner);
        try {
            connection.Open();
            using (var command = connection.CreateCommand()) {
                command.CommandText = "PRAGMA application_id";
                if (Convert.ToInt64(command.ExecuteScalar()) != ApplicationId) throw new InvalidDataException("Writer registry identity");
                command.CommandText = "SELECT sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'";
                using var rows = command.ExecuteReader();
                if (!rows.Read() || rows.GetString(0) != Table || rows.Read()) throw new InvalidDataException("Writer registry schema");
            }
            using (var command = connection.CreateCommand()) {
                command.CommandText = "PRAGMA synchronous=FULL";
                command.ExecuteNonQuery();
            }
            writer.Mutate("INSERT INTO workspace_owner VALUES (1,$token,$owner)");
            return writer;
        } catch {
            writer.Dispose();
            throw;
        }
    }

    private void Mutate(string sql)
    {
        lock (db)
        {
        using var tx = db.BeginTransaction(deferred: false);
        using var command = db.CreateCommand();
        command.Transaction = tx;
        command.CommandText = sql;
        command.Parameters.AddWithValue("$token", token);
        command.Parameters.AddWithValue("$owner", owner);
        if (command.ExecuteNonQuery() != 1) throw new InvalidOperationException("Workspace writer ownership changed");
        tx.Commit();
        }
    }

    // Call only after the parent and all effect-bearing subprocesses have reached confirmed exit.
    internal void ConfirmClosed() =>
        Mutate("DELETE FROM workspace_owner WHERE slot=1 AND token=$token AND owner=$owner");

    internal void Verify()
    {
        lock (db)
        {
        using var command = db.CreateCommand();
        command.CommandText = "SELECT 1 FROM workspace_owner WHERE slot=1 AND token=$token AND owner=$owner";
        command.Parameters.AddWithValue("$token", token);
        command.Parameters.AddWithValue("$owner", owner);
        if (command.ExecuteScalar() is null)
            throw new UnauthorizedAccessException("Workspace writer ownership was lost");
        }
    }

    // Exceptions, loss of owner and ambiguous exits keep the durable row for reconciliation.
    public void Dispose()
    {
        lock (db)
        {
            if (disposed) return;
            disposed = true;
            try { db.Dispose(); }
            finally { file.Dispose(); }
        }
    }
}
