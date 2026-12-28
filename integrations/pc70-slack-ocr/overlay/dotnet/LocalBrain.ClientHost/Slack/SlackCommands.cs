using System.Text.Json;
using LocalBrain.ClientHost.Ocr;

namespace LocalBrain.ClientHost.Slack;

internal static class SlackCommands
{
    internal static async Task Run(string[] args)
    {
        string Option(string name){var i=Array.IndexOf(args,name);return i>=0&&i+1<args.Length?args[i+1]:throw new ArgumentException("SLACK_ARGUMENT_REQUIRED");}
        var operation=args.FirstOrDefault()??"capabilities";
        if(operation=="capabilities"){
            Console.WriteLine(JsonSerializer.Serialize(new{feature="slack",enabled=false,configuration_required=true,external_ai="deny",arbitrary_commands=false,automatic_adoption=false}));return;
        }
        var options=SlackOptions.Load(Option("--config"));
        if(operation is not ("serve" or "verify") || args.Contains("--web-config"))throw new InvalidOperationException("OCR_ONLY");
        if(operation=="verify"){
            using var identityApi=new SlackApi(options);using var deadline=new CancellationTokenSource(TimeSpan.FromSeconds(40));
            await identityApi.ValidateIdentity(options,deadline.Token);
            Console.WriteLine(JsonSerializer.Serialize(new{status="identity_verified",enabled=options.Enabled,messages_read=0,posts_sent=0,models_started=0}));return;
        }
        if(!options.Enabled)throw new InvalidOperationException("SLACK_DISABLED");
        using var stop=new CancellationTokenSource();Console.CancelKeyPress+=(_,e)=>{e.Cancel=true;stop.Cancel();};
        Directory.CreateDirectory(options.Root);
        using var owner=new FileStream(Path.Combine(options.Root,"host.lock"),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.None);
        using var store=new SlackStore(options);
        var ocr=OcrConfig.Read()!;

        using var gateway=new GatewayClient(ClientConfig.Load(),slackGatewayLoopback:options.LocalGatewayLoopback);
        if(options.LocalGatewayLoopback){
            using var probe=new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await gateway.CheckLocalSlack(probe.Token);
        }
        using var api=new SlackApi(options);
        var priority=new SlackPriority(ocr);
        var processor=new SlackProcessor(options,store,api,new SlackLocalInference(gateway,store),ocr,priority);
        store.Recover();
        SlackStagingFiles.Reconcile(ocr,store);
        var scheduler=new OcrScheduler(ocr);
        var schedulerTask=scheduler.RunAsync(stop.Token);
        if(schedulerTask.IsCompleted){
            await schedulerTask;
            throw new InvalidOperationException("SLACK_LOCAL_OCR_SCHEDULER_UNAVAILABLE");
        }
        var tasks=new List<Task>{
            schedulerTask,
            new SlackSocket(options,store,api).Run(stop.Token),
            SlackSocket.Replies(store,api,stop.Token),
            processor.Run(stop.Token)
        };
        tasks.Add(processor.Maintenance(stop.Token));
        tasks.Add(SlackFileDelivery.Run(store,api,stop.Token));
        try{var ended=await Task.WhenAny(tasks);await ended;}
        finally{stop.Cancel();try{await Task.WhenAll(tasks);}catch(OperationCanceledException){}}
    }
}
