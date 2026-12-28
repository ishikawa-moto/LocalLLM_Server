using LocalBrain.ClientHost;
using LocalBrain.ClientHost.AgentV2;

try
{
    if (args.FirstOrDefault() == "trial-agent-v2")
    {
        if (args.Length < 3) throw new ArgumentException("trial-agent-v2 requires an absolute trial directory and a command");
        await RunnerMcpScope.RunTrialAgentAsync(args[1], args[2..]);
        return;
    }
    if (args.FirstOrDefault() == "runner-mcp")
    {
        if (args.Length != 2) throw new ArgumentException("runner-mcp requires one absolute trial directory");
        await RunnerMcpScope.StartAsync(args[1]);
        return;
    }
    // Explicit administrative test command. Never loads production configuration or opens DefaultRoot.
    if (args.FirstOrDefault() == "review-qualification") {
        await ReviewQualification.RunAsync(args.Skip(1).ToArray()); return;
    }
    if(args.FirstOrDefault()=="slack"){
        try{await LocalBrain.ClientHost.Slack.SlackCommands.Run(args.Skip(1).ToArray());}
        catch(OperationCanceledException){}
        catch(Exception error){Console.Error.WriteLine(System.Text.Json.JsonSerializer.Serialize(new{component="slack",error_type=error.GetType().Name,code="SLACK_STOPPED_CONFIGURATION_OR_OPERATOR_ATTENTION_REQUIRED"}));Environment.ExitCode=2;}
        return;
    }
    if(args.FirstOrDefault()=="ocr"){
        await LocalBrain.ClientHost.Ocr.OcrCommands.RunAsync(args.Skip(1).ToArray());return;
    }
    if (args.FirstOrDefault() == "host-action")
    {
        await SideEffectGate.RunRelayAsync();
        return;
    }
    var config = ClientConfig.Load();
    WorkspaceWriter.Configure(config.WorkspaceWriter);
    var audit = new Audit(config);
    var command = args.FirstOrDefault()?.ToLowerInvariant() ?? "serve";
    if (command == "register-project")
    {
        Console.WriteLine(new ProjectAllowlist(config).Register(args.ElementAtOrDefault(1) ?? Environment.CurrentDirectory));
    }
    else if (command == "mcp")
    {
        McpStdio.Configure();
        using var gateway = new GatewayClient(config);
        await new McpServer(gateway,config).RunAsync();
    }
    else if (command == "review")
    {
        await new ReviewRunner(config, new ProjectAllowlist(config), audit).RunAsync(args.Skip(1).ToArray());
    }
    else if (command == "agent-v2")
    {
        await AgentV2Commands.RunAsync(args.Skip(1).ToArray(), new ProjectAllowlist(config), config);
    }
    else if (command == "agent-v2-mcp")
    {
        McpStdio.Configure();
        await new AgentV2McpServer(new ProjectAllowlist(config), config).RunAsync();
    }
    else if (command == "agent-task-worker")
    {
        await TaskAgentCoordinator.RunWorkerAsync(args.ElementAtOrDefault(1)??throw new ArgumentException("Managed task directory is required"),config);
    }
    else if (command == "model-relay")
    {
        await ModelRelay.RunAsync(config.BridgePort);
    }
    else if (command == "serve")
    {
        using var gateway = new GatewayClient(config); using var stop = new CancellationTokenSource();
        Console.CancelKeyPress += (_, eventArgs) => { eventArgs.Cancel = true; stop.Cancel(); };
        await new Bridge(config, gateway, audit).RunAsync(stop.Token);
    }
    else throw new ArgumentException("Commands: serve, mcp, review, agent-v2, agent-v2-mcp, model-relay, register-project");
}
catch (Exception error)
{
    Console.Error.WriteLine(System.Text.Json.JsonSerializer.Serialize(new { error = error.Message, cause = error.GetType().Name,
        timestamp = DateTimeOffset.UtcNow }));
    Environment.ExitCode = 1;
}
