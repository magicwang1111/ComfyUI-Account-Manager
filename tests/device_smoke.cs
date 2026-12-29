// Built separately, never included in employee packages. Uses no real account or trust store.
using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Windows.Forms;

internal static class Smoke {
    static void Picture(string path, Reply pending) {
        using (var form = new RegistrationForm(pending, "", "DESIGN-01    /    Windows 10.0.26100")) {
            if (pending == null) form.Example();
            form.StartPosition = FormStartPosition.Manual;
            form.Location = new Point(-30000, -30000);
            form.ShowInTaskbar = false;
            form.Show();
            Application.DoEvents();
            using (var bitmap = new Bitmap(form.Width, form.Height)) {
                form.DrawToBitmap(bitmap, new Rectangle(0, 0, form.Width, form.Height));
                bitmap.Save(path, ImageFormat.Png);
            }
        }
    }
    [STAThread]
    static void Main(string[] args) {
        Application.EnableVisualStyles();
        ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
        using (var root = Device.RootCertificate()) {
            if (root.HasPrivateKey) throw new Exception();
        }
        var pending = new Reply { id = "0123456789abcdef0123456789abcdef", asset = "WIN-A2B710F085" };
        if (args.Length == 1 && args[0] == "check-service") {
            try { Device.Post("poll", new {}); throw new Exception(); }
            catch (WebException ex) {
                using (var resp = (HttpWebResponse)ex.Response) {
                    if (resp == null || resp.StatusCode != HttpStatusCode.BadRequest) throw;
                    Console.WriteLine("Verified TLS and rejected empty request");
                }
            }
            return;
        }
        Picture("register.png", null);
        Picture("pending.png", pending);
        var data = Device.Create("application.bin", "林晓", "staff_one");
        try {
            var restored = Device.Restore("application.bin");
            if (restored.body.csr != data.body.csr || restored.body.token != data.body.token ||
                restored.body.employee != "林晓" || restored.body.username != "staff_one") throw new Exception();
            Console.WriteLine(data.body.csr);
            Console.Out.Flush();
            var cert = Convert.FromBase64String(Console.ReadLine());
            using (var identity = Device.WithKey(restored, pending.asset, System.Text.Encoding.ASCII.GetString(cert))) {
                if (!identity.HasPrivateKey) throw new Exception();
                using (var rsa = System.Security.Cryptography.X509Certificates.RSACertificateExtensions.GetRSAPrivateKey(identity)) {
                    byte[] test = {1,2,3};
                    byte[] sig = rsa.SignData(test, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
                    if (!rsa.VerifyData(test, sig, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1)) throw new Exception();
                }
            }
        } finally {
            using (var key = CngKey.Open(data.keyName, new CngProvider(data.provider))) key.Delete();
        }
    }
}
