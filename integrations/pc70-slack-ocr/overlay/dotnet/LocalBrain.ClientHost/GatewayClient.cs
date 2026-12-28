using System.Net;
using System.Net.Http.Headers;
using System.Security.Cryptography.X509Certificates;
using System.Text.Json;
using LocalBrain.ClientHost.AgentV2;

namespace LocalBrain.ClientHost;

internal sealed class GatewayClient : IDisposable
{
    private readonly HttpClient client;
    private readonly Lazy<HttpClient> slackClient;
    public GatewayClient(ClientConfig config, bool slackGatewayLoopback = false)
    {
        var gatewayUri = new Uri(config.GatewayBaseUrl);
        if (slackGatewayLoopback)
            _ = SlackLoopbackEndpoint(gatewayUri, new DnsEndPoint(gatewayUri.IdnHost, gatewayUri.Port));
        if(slackGatewayLoopback)
        {
            var transport=SlackLocalTls.Open(config,gatewayUri);
            client=new HttpClient(new DenyGeneral()){BaseAddress=gatewayUri};
            slackClient=new Lazy<HttpClient>(()=>transport);
            _=slackClient.Value;
            return;
        }
        var handler = new HttpClientHandler();
        handler.ClientCertificates.Add(config.LoadCertificate());
        // This installation uses an offline private CA and publishes no CRL.
        // Normal Windows chain, validity, hostname, and EKU checks still apply.
        handler.CheckCertificateRevocationList = false;
        client = new HttpClient(handler) { BaseAddress = gatewayUri, Timeout = Timeout.InfiniteTimeSpan };
        slackClient=new Lazy<HttpClient>(()=>{
        var localHandler=new SocketsHttpHandler{UseProxy=false,AllowAutoRedirect=false,ConnectTimeout=TimeSpan.FromSeconds(5)};
        localHandler.SslOptions.ClientCertificates=new X509CertificateCollection{config.LoadCertificate()};
        localHandler.SslOptions.CertificateRevocationCheckMode=X509RevocationMode.NoCheck;
        localHandler.ConnectCallback=async(context,token)=>{
            IPEndPoint target;
            if (slackGatewayLoopback)
            {
                target = SlackLoopbackEndpoint(gatewayUri, context.DnsEndPoint);
            }
            else
            {
                var addresses = await Dns.GetHostAddressesAsync(context.DnsEndPoint.Host, token);
                if (addresses.Length == 0 || addresses.Any(address => !Slack.SlackLan.IsPrivate(address)))
                    throw new UnauthorizedAccessException("SLACK_GATEWAY_MUST_BE_PRIVATE_LAN");
                target = new IPEndPoint(addresses[0], context.DnsEndPoint.Port);
            }
            var socket=new System.Net.Sockets.Socket(System.Net.Sockets.SocketType.Stream,System.Net.Sockets.ProtocolType.Tcp);
            try{await socket.ConnectAsync(target,token);return new System.Net.Sockets.NetworkStream(socket,ownsSocket:true);}catch{socket.Dispose();throw;}
        };
        return new HttpClient(localHandler){BaseAddress=gatewayUri,Timeout=Timeout.InfiniteTimeSpan};
        });
    }
    private sealed class DenyGeneral : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,CancellationToken token)
            =>throw new UnauthorizedAccessException("SLACK_GENERAL_DENIED");
    }
    internal async Task CheckLocalSlack(CancellationToken ct)
    {
        using var request=new HttpRequestMessage(HttpMethod.Get,"/v1/slack/capabilities");
        request.Headers.Add("X-LocalBrain-Approval-Owner",DecisionProtocol.Owner);
        using var response=await slackClient.Value.SendAsync(request,ct);
        response.EnsureSuccessStatusCode();
        using var json=JsonDocument.Parse(await response.Content.ReadAsByteArrayAsync(ct));
        var v=json.RootElement;
        if(v.GetProperty("schema").GetString()!="localbrain.slack-capabilities.v1" ||
           !v.GetProperty("enabled").GetBoolean() || !v.GetProperty("chat").GetBoolean() ||
           v.GetProperty("automatic_adoption").GetBoolean() || v.GetProperty("cloud_fallback").GetBoolean())
            throw new InvalidDataException("SLACK_CAPABILITIES");
    }
    internal static IPEndPoint SlackLoopbackEndpoint(Uri gateway, DnsEndPoint destination)
    {
        if (gateway.Scheme != Uri.UriSchemeHttps || gateway.Port != 28444 ||
            gateway.UserInfo.Length != 0 || gateway.AbsolutePath != "/" ||
            gateway.Query.Length != 0 || gateway.Fragment.Length != 0 ||
            destination.Port != gateway.Port ||
            !string.Equals(destination.Host, gateway.IdnHost, StringComparison.OrdinalIgnoreCase))
            throw new UnauthorizedAccessException("SLACK_LOOPBACK_DESTINATION_MISMATCH");
        // The socket uses IPv4 loopback. HttpClient still authenticates the configured HTTPS name.
        return new IPEndPoint(IPAddress.Loopback, gateway.Port);
    }
    // Disposable HTTP fixture only. Production always uses the configured existing certificate above.
    internal GatewayClient(Uri baseAddress,HttpMessageHandler fixtureHandler){client=new(fixtureHandler){BaseAddress=baseAddress,Timeout=Timeout.InfiniteTimeSpan};slackClient=new(()=>client);}
    internal async Task<string> SlackJsonAsync(string path,string json,CancellationToken token)
    {
        if(!Slack.RestrictedExecution.Active||path is not("/v1/slack/chat" or "/v1/slack/review" or "/v1/slack/proposal" or "/v1/slack/apply" or "/v1/slack/status" or "/v1/slack/retire" or "/v1/slack/cancel" or "/v1/slack/retry"))throw new UnauthorizedAccessException("SLACK_PRIVATE_ROUTE_DENIED");
        var bytes=System.Text.Encoding.UTF8.GetBytes(json);if(bytes.Length>65536)throw new InvalidDataException("SLACK_LOCAL_INPUT_SIZE");
        using var deadline=CancellationTokenSource.CreateLinkedTokenSource(token);deadline.CancelAfter(TimeSpan.FromSeconds(path is "/v1/slack/chat" or "/v1/slack/retry"?125:90));
        using var request=new HttpRequestMessage(HttpMethod.Post,path){Content=new ByteArrayContent(bytes)};request.Content.Headers.ContentType=new("application/json");
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Request-Id",Guid.NewGuid().ToString());
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Approval-Owner",DecisionProtocol.Owner);
        using var response=await slackClient.Value.SendAsync(request,HttpCompletionOption.ResponseHeadersRead,deadline.Token);
        if(!response.IsSuccessStatusCode)throw new HttpRequestException("SLACK_LOCAL_GATEWAY_REJECTED",null,response.StatusCode);
        await using var stream=await response.Content.ReadAsStreamAsync(deadline.Token);using var output=new MemoryStream();var buffer=new byte[8192];int count;
        while((count=await stream.ReadAsync(buffer,deadline.Token))>0){if(output.Length+count>128000)throw new InvalidDataException("SLACK_LOCAL_RESPONSE_SIZE");output.Write(buffer,0,count);}
        return System.Text.Encoding.UTF8.GetString(output.ToArray());
    }
    internal async Task<string> SlackOcrJsonAsync(string action,string json,CancellationToken token)
    {
        if(!Slack.RestrictedExecution.Active || action is not ("submit" or "status" or "result" or "cancel" or "forget"))throw new UnauthorizedAccessException("SLACK_OCR_ROUTE_DENIED");
        var bytes=System.Text.Encoding.UTF8.GetBytes(json);if(bytes.Length>6*1024*1024)throw new InvalidDataException("SLACK_OCR_REQUEST_SIZE");
        using var deadline=CancellationTokenSource.CreateLinkedTokenSource(token);deadline.CancelAfter(TimeSpan.FromSeconds(30));
        using var request=new HttpRequestMessage(HttpMethod.Post,"/v1/slack-ocr/"+action){Content=new ByteArrayContent(bytes)};
        request.Content.Headers.ContentType=new("application/json");request.Headers.TryAddWithoutValidation("X-LocalBrain-Approval-Owner",DecisionProtocol.Owner);
        using var response=await slackClient.Value.SendAsync(request,HttpCompletionOption.ResponseHeadersRead,deadline.Token);
        if(!response.IsSuccessStatusCode)throw new HttpRequestException("SLACK_OCR_GATEWAY_REJECTED",null,response.StatusCode);
        await using var input=await response.Content.ReadAsStreamAsync(deadline.Token);using var output=new MemoryStream();var buffer=new byte[8192];int count;
        while((count=await input.ReadAsync(buffer,deadline.Token))>0){if(output.Length+count>16*1024*1024)throw new InvalidDataException("SLACK_OCR_RESPONSE_SIZE");output.Write(buffer,0,count);}
        return System.Text.Encoding.UTF8.GetString(output.ToArray());
    }
    internal async Task<string> ChatOcrJsonAsync(string path,string json,CancellationToken token)
    {
        if(!Slack.RestrictedExecution.Active||path is not("/v1/chat-ocr/next" or "/v1/chat-ocr/update"))throw new UnauthorizedAccessException("CHAT_OCR_PRIVATE_ROUTE_DENIED");
        var bytes=System.Text.Encoding.UTF8.GetBytes(json);if(bytes.Length>16*1024*1024)throw new InvalidDataException("CHAT_OCR_LOCAL_INPUT_SIZE");
        using var deadline=CancellationTokenSource.CreateLinkedTokenSource(token);deadline.CancelAfter(TimeSpan.FromSeconds(35));
        using var request=new HttpRequestMessage(HttpMethod.Post,path){Content=new ByteArrayContent(bytes)};request.Content.Headers.ContentType=new("application/json");
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Request-Id",Guid.NewGuid().ToString());
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Approval-Owner",DecisionProtocol.Owner);
        using var response=await slackClient.Value.SendAsync(request,HttpCompletionOption.ResponseHeadersRead,deadline.Token);
        if(!response.IsSuccessStatusCode)throw new HttpRequestException("CHAT_OCR_GATEWAY_REJECTED",null,response.StatusCode);
        await using var input=await response.Content.ReadAsStreamAsync(deadline.Token);using var output=new MemoryStream();var buffer=new byte[8192];int count;
        while((count=await input.ReadAsync(buffer,deadline.Token))>0){if(output.Length+count>6*1024*1024)throw new InvalidDataException("CHAT_OCR_LOCAL_RESPONSE_SIZE");output.Write(buffer,0,count);}
        return System.Text.Encoding.UTF8.GetString(output.ToArray());
    }
    private bool HostOwnedPath(string path)
    {
        var normalized=Uri.UnescapeDataString(new Uri(client.BaseAddress!,path).AbsolutePath).TrimEnd('/');
        return normalized.Equals("/v1/brain/apply-decision",StringComparison.OrdinalIgnoreCase) || normalized.Equals("/v1/brain/apply-human-decision",StringComparison.OrdinalIgnoreCase);
    }

    public async Task<HttpResponseMessage> SendAsync(HttpMethod method, string path, Stream? body, string? contentType,
        long? contentLength, string requestId, CancellationToken cancellationToken)
    {
        var normalizedPath=new Uri(client.BaseAddress!,path).AbsolutePath;
        var slackPath=normalizedPath.StartsWith("/v1/slack/",StringComparison.Ordinal);
        if(Uri.UnescapeDataString(normalizedPath).StartsWith("/v1/chat-ocr/",StringComparison.OrdinalIgnoreCase))throw new UnauthorizedAccessException("CHAT_OCR_ROUTE_REQUIRES_HOST_OWNER");
        if(slackPath||Slack.RestrictedExecution.Active)
            throw new UnauthorizedAccessException("SLACK_ROUTE_REQUIRES_RESTRICTED_HOST_OWNER");
        if(HostOwnedPath(path))throw new UnauthorizedAccessException("Decision adoption requires the owning Windows Host's durable approval dispatch");
        using var request = new HttpRequestMessage(method, path);
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Request-Id", requestId);
        if (body is not null)
        {
            request.Content = new StreamContent(body);
            if (MediaTypeHeaderValue.TryParse(contentType, out var mediaType)) request.Content.Headers.ContentType = mediaType;
            if (contentLength >= 0) request.Content.Headers.ContentLength = contentLength;
        }
        return await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellationToken);
    }
    internal async Task<(int Status,string Json)> SendOwnedDecisionAsync(HostTaskJournal journal,DecisionAdoption.Reservation reservation,CancellationToken token)
    {
        Slack.RestrictedExecution.DenyAgentTools();
        if(!OperatingSystem.IsWindows() || HostTaskJournal.Current!=journal)throw new UnauthorizedAccessException("Adoption needs its current Windows Host journal");
        var persisted=journal.Canonical.DecisionApproval(journal.TaskId,reservation.ApprovalId);
        var bytes=DecisionProtocol.Utf8.GetBytes(reservation.Json);var payload=DecisionProtocol.Parse(reservation.Json);
        var approval=payload.GetProperty("approval");
        var route=approval.GetProperty("operation").GetString() switch{"decision"=>"/v1/brain/apply-decision","human-decision"=>"/v1/brain/apply-human-decision",_=>throw new UnauthorizedAccessException("Unknown owned adoption route")};
        if(!persisted.Reserved || persisted.ResultHash is not null || persisted.RequestHash!=reservation.RequestHash ||
            reservation.Route!=route || CanonicalStore.Hash(bytes)!=persisted.RequestHash ||
            !journal.Canonical.ReadEvidence(persisted.RequestHash).SequenceEqual(bytes) ||
            approval.GetProperty("task_id").GetString()!=journal.TaskId || approval.GetProperty("owner").GetString()!=DecisionProtocol.Owner ||
            approval.GetProperty("approval_id").GetString()!=reservation.ApprovalId)
            throw new UnauthorizedAccessException("Adoption transport is not bound to its durable Host reservation");
        using var deadline=CancellationTokenSource.CreateLinkedTokenSource(token);deadline.CancelAfter(TimeSpan.FromSeconds(60));
        using var request=new HttpRequestMessage(HttpMethod.Post,route);
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Request-Id",Guid.NewGuid().ToString());
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Approval-Owner",DecisionProtocol.Owner);
        request.Content=new ByteArrayContent(bytes);request.Content.Headers.ContentType=new("application/json");request.Content.Headers.ContentLength=bytes.LongLength;
        journal.Record("decision_adoption_transport_started",new{approval_id=reservation.ApprovalId,request_hash=reservation.RequestHash,route,content_length=bytes.LongLength,execution_owner=DecisionProtocol.Owner},"host_verified");
        using var response=await client.SendAsync(request,HttpCompletionOption.ResponseHeadersRead,deadline.Token);
        await using var input=await response.Content.ReadAsStreamAsync(deadline.Token);using var output=new MemoryStream();var buffer=new byte[8192];
        int count;while((count=await input.ReadAsync(buffer,deadline.Token))>0){if(output.Length+count>250000)throw new InvalidDataException("Adoption response exceeds protocol budget");output.Write(buffer,0,count);}
        var responseBytes=output.ToArray();var responseJson=DecisionProtocol.Utf8.GetString(responseBytes);
        if((int)response.StatusCode is >=400 and <500 && (int)response.StatusCode is not (408 or 429) && !BoundBusinessRejection(responseJson,payload.GetProperty("request_id").GetString()!)){
            var responseHash=journal.Canonical.PutEvidence(responseBytes);
            journal.Record("decision_adoption_transport_denied",new{approval_id=reservation.ApprovalId,request_hash=reservation.RequestHash,response_hash=responseHash,http_status=(int)response.StatusCode,route,automatic_retry=false},"authenticated_server_response");
            throw new HttpRequestException("Owned adoption transport was denied without a bound adoption receipt",null,response.StatusCode);
        }
        return ((int)response.StatusCode,responseJson);
    }

    private static bool BoundBusinessRejection(string json,string requestId)
    {
        try{
            var value=DecisionProtocol.Parse(json);
            DecisionProtocol.Keys(value,value.TryGetProperty("audit_id",out _)?["status","reason_code","reason","request_id","audit_id"]:["status","reason_code","reason","request_id"]);
            return DecisionProtocol.Text(value,"status",32)=="rejected"&&DecisionProtocol.Text(value,"request_id",80)==requestId&&
                DecisionProtocol.Text(value,"reason_code",80).Length>0&&DecisionProtocol.Text(value,"reason",2000).Length>0&&
                (!value.TryGetProperty("audit_id",out var audit)||Guid.TryParseExact(audit.GetString(),"D",out _));
        }catch(Exception e) when(e is JsonException or InvalidDataException or ArgumentException or InvalidOperationException){return false;}
    }

    internal async Task<string> SendOwnedDecisionReviewAsync(HostTaskJournal journal,string path,string json,CancellationToken token)
    {
        Slack.RestrictedExecution.DenyAgentTools();
        if(path!="/v1/brain/decision-review-register"||!OperatingSystem.IsWindows()||HostTaskJournal.Current!=journal)throw new UnauthorizedAccessException("Decision review registration requires the current Windows Host owner");
        var payload=DecisionProtocol.Parse(json);
        DecisionProtocol.Keys(payload,"proposal_id","request_mode","host_policy_hash","task_id","workspace_id");
        if(payload.GetProperty("task_id").GetString()!=journal.TaskId||payload.GetProperty("workspace_id").GetString()!=journal.Canonical.GetTask(journal.TaskId)!.WorkspaceId)throw new UnauthorizedAccessException("Review registration belongs to another owner");
        using var deadline=CancellationTokenSource.CreateLinkedTokenSource(token);deadline.CancelAfter(TimeSpan.FromSeconds(20));
        var bytes=DecisionProtocol.Utf8.GetBytes(json);using var request=new HttpRequestMessage(HttpMethod.Post,path);
        request.Headers.TryAddWithoutValidation("X-LocalBrain-Request-Id",Guid.NewGuid().ToString());request.Headers.TryAddWithoutValidation("X-LocalBrain-Approval-Owner",DecisionProtocol.Owner);
        request.Content=new ByteArrayContent(bytes);request.Content.Headers.ContentType=new("application/json");request.Content.Headers.ContentLength=bytes.LongLength;
        journal.Record("decision_review_registration_transport",new{request_hash=CanonicalStore.Hash(bytes),route=path,execution_owner=DecisionProtocol.Owner},"host_verified");
        using var response=await client.SendAsync(request,HttpCompletionOption.ResponseHeadersRead,deadline.Token);
        await using var stream=await response.Content.ReadAsStreamAsync(deadline.Token);using var output=new MemoryStream();var buffer=new byte[8192];int count;
        while((count=await stream.ReadAsync(buffer,deadline.Token))>0){if(output.Length+count>250000)throw new InvalidDataException("Review response exceeds budget");output.Write(buffer,0,count);}
        var result=DecisionProtocol.Utf8.GetString(output.ToArray());if(!response.IsSuccessStatusCode)throw new HttpRequestException(result,null,response.StatusCode);return result;
    }
    public async Task<string> JsonAsync(HttpMethod method, string path, string json, CancellationToken cancellationToken = default)
    {
        await using var body = new MemoryStream(System.Text.Encoding.UTF8.GetBytes(json));
        using var response = await SendAsync(method, path, body, "application/json", body.Length, Guid.NewGuid().ToString(), cancellationToken);
        var result = await response.Content.ReadAsStringAsync(cancellationToken);
        if (!response.IsSuccessStatusCode) throw new HttpRequestException(result, null, response.StatusCode);
        return result;
    }
    public void Dispose(){client.Dispose();if(slackClient.IsValueCreated&&!ReferenceEquals(client,slackClient.Value))slackClient.Value.Dispose();}
}
