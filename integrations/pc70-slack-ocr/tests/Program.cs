using System.Globalization;
using System.Text;
using System.Text.Json;
using LocalBrain.ClientHost;
using LocalBrain.ClientHost.Ocr;
using LocalBrain.ClientHost.Slack;

var uri = new Uri("https://receiver.fixture:28444/");
var endpoint = GatewayClient.SlackLoopbackEndpoint(uri, new System.Net.DnsEndPoint(uri.IdnHost, uri.Port));
if (!endpoint.Address.Equals(System.Net.IPAddress.Loopback) || endpoint.Port != 28444)
    throw new Exception("PC70 dedicated endpoint is not bound to loopback");
try {
    GatewayClient.SlackLoopbackEndpoint(uri, new System.Net.DnsEndPoint("other.fixture", uri.Port));
    throw new Exception("Unexpected destination was accepted");
} catch (UnauthorizedAccessException) {}
Console.WriteLine("PASS dedicated HTTPS loopback and wrong destination refused");

var now=DateTimeOffset.UtcNow;
var slackTs=(now.ToUnixTimeMilliseconds()/1000m).ToString("0.000000",CultureInfo.InvariantCulture);
var evidence="""{"text":"INV0ICE 123","pages":[{"page":1,"tables":[{"rows":1,"columns":1,"cells":[{"row_index":0,"column_index":0,"text":"INV0ICE"}]}]}]}""";
var fixtureRoot=Path.Combine(AppContext.BaseDirectory,"verification-"+Guid.NewGuid().ToString("N"));
Directory.CreateDirectory(fixtureRoot);
using var api=new SlackApi(new NoNetwork(),"placeholder","placeholder");
await Verify("default", "<@UBOT> unapproved", "INVOICE 123", [".html"]);
await Verify("markdown", "<@UBOT> unapproved Markdownで返して。", "INVOICE 123", [".md"]);
await Verify("structured", "<@UBOT> unapproved Markdownで返して。JSONとCSVも。", "INVOICE 123", [".md",".json",".csv"]);
await Verify("html priority", "<@UBOT> unapproved HTMLとMarkdownで返して。", "INVOICE 123", [".html"]);
await Verify("html fallback", "<@UBOT> unapproved", "<div>INVOICE 123", [".md"]);
Console.WriteLine("PASS legacy filenames, format selection, thread binding, duplicate intake and uncertain delivery");

async Task Verify(string label,string request,string corrected,string[] extensions)
{
    var root=Path.Combine(fixtureRoot,Guid.NewGuid().ToString("N"));
    Directory.CreateDirectory(root);
    var options=new SlackOptions(true,root,"TTEST","CTEST","UBOT",Path.Combine(root,"app"),Path.Combine(root,"bot"),
        ReturnFileResults:true,LocalGatewayLoopback:true);
    options.Validate();
    var body=new Dictionary<string,object>{
        ["type"]="app_mention",["channel"]="CTEST",["user"]="UTEST",["text"]=request,["ts"]=slackTs,
        ["files"]=new[]{new{id="FTEST"}}
    };
    SlackMention? Parse(Dictionary<string,object> ev,string team="TTEST")=>
        SlackMention.Parse(JsonSerializer.SerializeToElement(new{type="event_callback",team_id=team,event_id="event1",@event=ev}),options,now);
    foreach(var (key,value) in new (string,object)[]{
        ("type","message"),("channel_type","im"),("channel","COTHER"),("files",Array.Empty<object>()),
        ("user","UBOT"),("subtype","message_changed"),("text","question")})
        if(Parse(new(body){[key]=value})!=null)throw new Exception(key);
    if(Parse(body,"TOTHER")!=null)throw new Exception("team");
    var message=Parse(body)??throw new Exception("Parse rejected valid image event");
    if(message.Text.Contains("unapproved"))throw new Exception("Free-form text entered stored job");
    var proofThread=(now.AddMinutes(-1).ToUnixTimeMilliseconds()/1000m).ToString("0.000000",CultureInfo.InvariantCulture);
    message=Parse(new(body){["thread_ts"]=proofThread})??throw new Exception("thread event");
    using var stop=new CancellationTokenSource(TimeSpan.FromSeconds(5));
    var inference=new LocalAnswer(stop,corrected);
    using(var store=new SlackStore(options)){
        var id=store.Accept(message,now.AddSeconds(-1),now).JobId??throw new Exception("accept");
        if(store.Accept(message,now.AddSeconds(-1),now).Status!="duplicate"||store.ClaimNext() is not null)
            throw new Exception("duplicate or missing acknowledgement gate");
        var ack=store.ClaimReply(now)??throw new Exception("acceptance missing");
        if(ack.Kind!="accepted"||ack.Thread!=proofThread)throw new Exception("acceptance destination");
        store.ReplySent(ack.Id,slackTs);
        if(!store.HasPendingJobs())throw new Exception("not queued");
        store.SaveAttachment(id,"FTEST",".png",[1,2,3]);
        store.BindOcr(id,"FTEST","ocrtest");
        store.SaveOcrResult(id,"FTEST",evidence);
        var ocr=new OcrConfig(true,root,root,"x","x","x",[],[],[],[],1,1,1,50,new string('a',64));
        var priority=SlackPriority.ForFixture(ocr,()=>new(100,100,0),()=>null);
        try{await new SlackProcessor(options,store,api,inference,ocr,priority).Run(stop.Token);}
        catch(TaskCanceledException e)when(inference.Calls==1 && e.CancellationToken==stop.Token){}
        if(inference.Calls!=1||store.GetJob(id).Phase!="complete")throw new Exception("completion");
        foreach(var ext in extensions){
            var file=store.ClaimResultFile(DateTimeOffset.UtcNow)??throw new Exception("no file");
            var prefix=ext switch{".csv"=>"ocr-csv-",".json"=>"ocr-json-",_=>"analysis-"};
            if(file.Filename!=prefix+id+ext||file.Thread!=proofThread||file.Channel!="CTEST"||
                !SlackApi.ValidResultUploadArgument(file.Filename,file.Bytes.Length))
                throw new Exception("wrong attachment: "+label);
            if(ext is ".md" or ".html"){
                var rendered=Encoding.UTF8.GetString(file.Bytes);
                if(!rendered.Contains("INVOICE 123")||rendered.Contains("INV0ICE"))throw new Exception("uncorrected primary");
            }
            store.HoldResultFile(file,true);
        }
        if(store.ClaimResultFile(DateTimeOffset.UtcNow)!=null)throw new Exception("extra artifact");
        var notification=store.ClaimReply(DateTimeOffset.UtcNow);
        if(label=="html fallback"){
            if(notification?.Kind!="progress"||notification.Thread!=proofThread)throw new Exception("fallback notification");
            store.ReplySent(notification.Id,slackTs);
        }else if(notification!=null)throw new Exception("unexpected standalone message");
    }
    using(var store=new SlackStore(options)){
        store.Recover();
        if(store.ClaimResultFile(DateTimeOffset.UtcNow)!=null||store.ClaimReply(DateTimeOffset.UtcNow)!=null||store.HasPendingJobs())
            throw new Exception("replay");
    }
    Console.WriteLine($"PASS {label} {string.Join(",",extensions)}");
}

internal sealed class NoNetwork:HttpMessageHandler
{
    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,CancellationToken cancellationToken)
        =>throw new InvalidOperationException("unexpected network");
}

internal sealed class LocalAnswer(CancellationTokenSource stop,string corrected):ISlackLocalInference
{
    internal int Calls{get;private set;}
    public Task<string> Chat(string requestId,string session,string context,string prompt,int outputTokens,int seconds,CancellationToken token){
        if(!RestrictedExecution.Active||prompt!=SlackMention.CorrectionTask||!context.Contains("INV0ICE")||context.Contains("unapproved"))throw new Exception("wrong local inference selection");
        Calls++;
        stop.Cancel();
        return Task.FromResult(corrected);
    }
    public Task<SlackReviewedCandidate?> Candidate(string session,string source,CancellationToken token)=>throw new Exception("unexpected review");
    public Task<string> RegisterProposal(string id,string reviewRequestId,string session,CancellationToken token)=>throw new Exception("unexpected proposal");
}
