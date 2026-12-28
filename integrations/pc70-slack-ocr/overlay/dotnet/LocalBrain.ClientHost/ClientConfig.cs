using System.Security.Cryptography.X509Certificates;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace LocalBrain.ClientHost;

internal sealed record ClientConfig(
    string GatewayBaseUrl,
    int BridgePort,
    string ClientCertificateThumbprint,
    string ProjectsFile,
    string AuditLog,
    int HeartbeatSeconds = 60,
    bool PersonalValidation = false,
    V3DevelopmentOptions? V3Development = null,
    PiRuntimeOptions? PiRuntime = null,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    AgentV2.WorkspaceWriterSettings? WorkspaceWriter = null)
{
    public static ClientConfig Load(string? explicitPath = null)
    {
        var baseDir = AppContext.BaseDirectory;
        var path = explicitPath ?? Environment.GetEnvironmentVariable("LOCALBRAIN_CLIENT_CONFIG") ?? Path.Combine(baseDir, "clientsettings.json");
        var config = JsonSerializer.Deserialize<ClientConfig>(File.ReadAllText(path), JsonOptions)
            ?? throw new InvalidOperationException("clientsettings.json is invalid");
        if (!Uri.TryCreate(config.GatewayBaseUrl, UriKind.Absolute, out var uri) || uri.Scheme != "https")
            throw new InvalidOperationException("GatewayBaseUrl must be an HTTPS URL");
        config.V3Development?.Validate();
        config.PiRuntime?.Validate();
        config.WorkspaceWriter?.Validate();
        return config with {
            ProjectsFile = Expand(config.ProjectsFile, baseDir),
            AuditLog = Expand(config.AuditLog, baseDir)
        };
    }

    public X509Certificate2 LoadCertificate()
    {
        var thumbprint = ClientCertificateThumbprint.Replace(" ", "", StringComparison.Ordinal).ToUpperInvariant();
        using var store = new X509Store(StoreName.My, StoreLocation.CurrentUser);
        store.Open(OpenFlags.ReadOnly);
        var cert = store.Certificates.Find(X509FindType.FindByThumbprint, thumbprint, validOnly: true)
            .OfType<X509Certificate2>().SingleOrDefault(c => c.HasPrivateKey);
        return cert ?? throw new InvalidOperationException("A valid LocalBrain client certificate with private key was not found");
    }

    public static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web) { WriteIndented = true };
    private static string Expand(string value, string baseDir) => Path.GetFullPath(Environment.ExpandEnvironmentVariables(value), baseDir);
}

// Trusted Host configuration only; never selected by a model request.
// Defaults are the managed PC73 Pi 1.4.0 runtime registered by the installation receipt.
internal sealed record PiRuntimeOptions(
    string PiExecutable = "/home/worker/localbrain-pi/releases/1.4.0-049f0c3/bin/pi",
    string AgentDirectory = "/home/worker/localbrain-pi/agent-049f0c3")
{
    internal void Validate()
    {
        foreach (var path in new[] { PiExecutable, AgentDirectory })
            if (path is null || !System.Text.RegularExpressions.Regex.IsMatch(path,
                    @"\A/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\z") ||
                path.Split('/').Any(part => part is "." or ".."))
                throw new InvalidDataException("Invalid trusted Pi runtime path");
    }
}

// This is trusted Host configuration, never part of a model task request.
// A disabled or absent setting leaves the existing managed route unchanged.
internal sealed record V3DevelopmentOptions(bool Enabled = false,
    string Distribution = "Ubuntu-24.04", string RuntimeRoot = "/home/worker/localbrain-v3",
    string? TokenizerPython = null, string? TokenizerPath = null, string? TokenizerScriptPath = null)
{
    internal void Validate()
    {
        if (!Enabled) return;
        if (!System.Text.RegularExpressions.Regex.IsMatch(Distribution ?? "", @"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\z") ||
            !System.Text.RegularExpressions.Regex.IsMatch(RuntimeRoot ?? "", @"\A/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\z") ||
            (RuntimeRoot ?? "").Split('/').Any(part => part is "." or "..") ||
            new[] { TokenizerPython, TokenizerPath, TokenizerScriptPath }.Any(path =>
                path is null || !System.Text.RegularExpressions.Regex.IsMatch(path, @"\A/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\z") ||
                path.Split('/').Any(part => part is "." or "..")))
            throw new InvalidDataException("Invalid trusted v3 development configuration");
    }
}
