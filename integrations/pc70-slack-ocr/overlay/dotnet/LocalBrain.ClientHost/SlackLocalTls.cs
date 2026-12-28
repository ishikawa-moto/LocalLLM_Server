using System.Net;
using System.Net.Security;
using System.Net.Sockets;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text.Json;

namespace LocalBrain.ClientHost;

internal static class SlackLocalTls
{
    internal sealed record Pins(string Url,string ClientSha256,string ServerSha256,string ClientIssuer,string ServerIssuer);
    static string Hash(X509Certificate2 cert)=>cert.GetCertHashString(HashAlgorithmName.SHA256);
    static X509ChainPolicy Trust(X509Certificate2 issuer,string oid){
        var p=new X509ChainPolicy{TrustMode=X509ChainTrustMode.CustomRootTrust,
            DisableCertificateDownloads=true,RevocationMode=X509RevocationMode.NoCheck,
            VerificationFlags=X509VerificationFlags.NoFlag};
        p.CustomTrustStore.Add(issuer);
        p.ApplicationPolicy.Add(new Oid(oid));
        return p;
    }
    internal static HttpClient Open(ClientConfig config,Uri uri){
        string path=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"LocalBrain-Slack-PC70","pins.json");
        var pins=JsonSerializer.Deserialize<Pins>(File.ReadAllBytes(path))??throw new InvalidDataException();
        using var store=new X509Store(StoreName.My,StoreLocation.CurrentUser);
        store.Open(OpenFlags.ReadOnly|OpenFlags.OpenExistingOnly);
        var own=store.Certificates.Single(x=>Hash(x)==pins.ClientSha256 && x.Thumbprint==config.ClientCertificateThumbprint);
        return Connect(uri,pins,own);
    }
    internal static HttpClient Connect(Uri uri,Pins pins,X509Certificate2 own){
        GatewayClient.SlackLoopbackEndpoint(uri,new DnsEndPoint(uri.IdnHost,uri.Port));
        if(uri.AbsoluteUri!=pins.Url || !own.HasPrivateKey || Hash(own)!=pins.ClientSha256 ||
           pins.ClientSha256==pins.ServerSha256 || pins.ClientIssuer==pins.ServerIssuer)
            throw new AuthenticationException("SLACK_BINDING");
        using var ca=X509CertificateLoader.LoadCertificate(Convert.FromBase64String(pins.ClientIssuer));
        using var chain=new X509Chain();
        chain.ChainPolicy=Trust(ca,"1.3.6.1.5.5.7.3.2");
        if(!chain.Build(own)||chain.ChainElements.Count!=2)
            throw new AuthenticationException("SLACK_CLIENT_CHAIN");
        var remote=X509CertificateLoader.LoadCertificate(Convert.FromBase64String(pins.ServerIssuer));
        var handler=new SocketsHttpHandler{UseProxy=false,AllowAutoRedirect=false,UseCookies=false,
            ConnectTimeout=TimeSpan.FromSeconds(5),MaxResponseHeadersLength=16};
        handler.SslOptions=new SslClientAuthenticationOptions{
            CertificateChainPolicy=Trust(remote,"1.3.6.1.5.5.7.3.1"),
            ClientCertificates=new X509CertificateCollection{own},
            LocalCertificateSelectionCallback=(_,_,_,_,_)=>own,
            RemoteCertificateValidationCallback=(_,cert,_,errors)=>errors==SslPolicyErrors.None &&
                cert is X509Certificate2 peer && Hash(peer)==pins.ServerSha256,
            EnabledSslProtocols=SslProtocols.Tls12|SslProtocols.Tls13
        };
        handler.ConnectCallback=async(ctx,token)=>{
            var dest=GatewayClient.SlackLoopbackEndpoint(uri,ctx.DnsEndPoint);
            var socket=new Socket(AddressFamily.InterNetwork,SocketType.Stream,ProtocolType.Tcp);
            try{await socket.ConnectAsync(dest,token);return new NetworkStream(socket,true);}
            catch{socket.Dispose();throw;}
        };
        return new HttpClient(handler){BaseAddress=uri,Timeout=Timeout.InfiniteTimeSpan};
    }
}
