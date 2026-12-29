using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows.Forms;

internal sealed class RegistrationForm : Form {
    readonly Button action;
    readonly TextBox employee, username;
    readonly Label status;
    internal string Employee { get { return employee.Text.Trim(); } }
    internal string Username { get { return username.Text.Trim(); } }

    T Add<T>(string text, int top, int height) where T:Control, new() {
        var c = new T { Text = text };
        c.SetBounds(30, top, 420, height);
        Controls.Add(c);
        return c;
    }
    internal RegistrationForm(Reply pending, string existing, string machine) {
        Text = "ComfyUI  ·  公司设备注册";
        BackColor = Color.White;
        ForeColor = Color.FromArgb(16, 40, 68);
        Font = new Font("Microsoft YaHei UI", 11);
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(480, 396);
        SuspendLayout();
        var title = Add<Label>(pending == null ? "申请员工账户" : "等待管理员审批", 23, 43);
        title.Font = new Font(Font.FontFamily, 17, FontStyle.Bold);
        Add<Label>(machine, 73, 32).AutoEllipsis = true;
        if (pending == null) {
            Add<Label>("员工姓名", 112, 27);
            employee = Add<TextBox>(existing, 141, 32);
            employee.MaxLength = 48;
            Add<Label>("用户名", 191, 27);
            username = Add<TextBox>(existing, 220, 32);
            username.MaxLength = 32;
            Add<Label>("英文字母开头，支持字母、数字和下划线，共 3 至 32 位。", 265, 54);
            if (existing.Length != 0) {
                title.Text = "绑定这台电脑";
                username.ReadOnly = true;
            }
        } else {
            Add<Label>("设备编号    " + pending.asset, 119, 36);
            Add<Label>("申请编号", 162, 25);
            var id = Add<TextBox>(pending.id, 191, 31);
            id.ReadOnly = true;
            id.BackColor = Color.White;
            id.BorderStyle = BorderStyle.None;
            id.ForeColor = ForeColor;
            status = Add<Label>("请将姓名、设备编号和申请编号发给管理员。\n请保留此窗口，获批后自动打开登录页。", 242, 78);
        }
        action = Add<Button>(pending == null ? (existing.Length == 0 ? "提交注册申请" : "申请绑定这台电脑") : "稍后继续", 324, 45);
        action.FlatStyle = FlatStyle.Flat;
        action.BackColor = Color.FromArgb(16, 94, 218);
        action.ForeColor = Color.White;
        if (pending == null) {
            AcceptButton = action;
            action.Click += (s,e) => {
                if (!Regex.IsMatch(Employee, @"\A[\w· .-]{1,48}\z") || !ValidName(Username)) {
                    MessageBox.Show(this, "请检查姓名和用户名格式。", "ComfyUI");
                } else DialogResult = DialogResult.OK;
            };
        } else {
            action.DialogResult = DialogResult.Cancel;
            CancelButton = action;
            ActiveControl = action;
        }
        ResumeLayout();
    }
    static bool ValidName(string name) { return Regex.IsMatch(name, @"\A[a-zA-Z][a-zA-Z0-9_]{2,31}\z"); }
    internal void Example() { employee.Text = "林晓"; username.Text = "staff_one"; }
    internal void Offline(bool offline) {
        status.Text = offline ? "暂时连不上公司网络，正在自动重试。\n本机已保存申请，请勿重复注册。" :
            "请将姓名、设备编号和申请编号发给管理员。\n请保留此窗口，获批后自动打开登录页。";
    }
    static WebExceptionStatus ErrorKind(WebException ex, out int code) {
        using (var response = ex.Response as HttpWebResponse) code = response == null ? 0 : (int)response.StatusCode;
        return ex.Status;
    }
    static void Enroll(string dir, string existing) {
        string path = Path.Combine(dir, "application.bin");
        string machine = Device.Computer + "    /    Windows " + Device.Version;
        Registration data;
        if (File.Exists(path)) {
            data = Device.Restore(path);
            if (existing.Length != 0 && data.body.username != existing)
                throw new Notice("此电脑已有其他账户的申请，请联系管理员核对。");
            Device.Trust();
        } else {
            using (var form = new RegistrationForm(null, existing, machine)) {
                if (form.ShowDialog() != DialogResult.OK) return;
                Device.Trust();
                data = Device.Create(path, form.Employee, form.Username);
            }
        }
        Reply pending;
        try { pending = Device.Post("request", data.body); }
        catch (WebException ex) {
            int code;
            var kind = ErrorKind(ex, out code);
            if (code == 400 || code == 409) {
                File.Delete(path);
                throw new Notice(code == 409 ? "该用户名或设备已有申请，请先向管理员确认进度。已注册的同事直接打开生成网址。" :
                                               "姓名、用户名或电脑名称无法登记，请联系管理员核对后重试。");
            }
            if (kind == WebExceptionStatus.TrustFailure || kind == WebExceptionStatus.SecureChannelFailure)
                throw new Notice("无法确认公司网站的身份，请停止操作并联系管理员。");
            throw new Notice(code == 429 ? "请求较多，请稍后再打开。本机已保存申请。" :
                "暂时联系不上注册服务。请连接公司网络后在本机再次双击注册工具，继续原申请。");
        }
        if (pending == null || !Regex.IsMatch(pending.id ?? "", @"\A[0-9a-f]{32}\z") ||
            !Regex.IsMatch(pending.asset ?? "", @"\AWIN-[0-9A-F]{10}\z"))
            throw new Notice("没有收到有效申请编号，请联系管理员。");
        Reply result = null;
        Exception failed = null;
        using (var wait = new RegistrationForm(pending, "", machine)) {
            wait.Shown += async (s,e) => {
                try {
                    while (wait.Visible) {
                        try {
                            result = await Task.Run(() => Device.Post("poll", new {token = data.body.token}));
                            if (!wait.Visible) return;
                            if (result.state != "pending") break;
                            wait.Offline(false);
                        } catch (WebException ex) {
                            int code;
                            var kind = ErrorKind(ex, out code);
                            if (kind == WebExceptionStatus.TrustFailure || kind == WebExceptionStatus.SecureChannelFailure ||
                                (code >= 400 && code < 500 && code != 429))
                                throw new Notice("暂时无法确认审批结果，请联系管理员核对。无需重新申请。");
                            if (wait.Visible) wait.Offline(true);
                        }
                        await Task.Delay(5000);
                    }
                } catch (Exception ex) { failed = ex; }
                if (wait.Visible) wait.DialogResult = DialogResult.OK;
            };
            if (wait.ShowDialog() != DialogResult.OK) return;
        }
        if (failed != null) throw failed;
        if (result.state == "expired" || result.state == "rejected" || result.state == "reset") {
            File.Delete(path);
            throw new Notice("原申请已过期、被拒绝或已重置。请向管理员确认后重新运行。");
        }
        if (result.state != "approved" && result.state != "active") throw new Notice("审批未完成，请联系管理员。");
        Device.Install(data, pending.asset, result);
        Process.Start(new ProcessStartInfo(Device.Login) { UseShellExecute = true });
    }
    [STAThread]
    static int Main(string[] args) {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
        try {
            string existing = "";
            if (args.Length == 2 && args[0] == "--existing" && ValidName(args[1])) existing = args[1];
            else if (args.Length != 0) throw new Notice("请直接双击注册工具。");
            string dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ComfyUI-Device", Device.Pin);
            Directory.CreateDirectory(dir);
            using (var gate = new FileStream(Path.Combine(dir,"registration.lock"), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None))
                Enroll(dir, existing);
            return 0;
        } catch (Notice ex) { MessageBox.Show(ex.Message, "ComfyUI"); }
        catch (IOException) { MessageBox.Show("请检查注册窗口是否已经打开，或联系管理员检查本机的保存权限。", "ComfyUI"); }
        catch (CryptographicException) { MessageBox.Show("本机无法完成身份验证或安装。请联系管理员，勿重复申请。", "ComfyUI"); }
        catch (Exception) { MessageBox.Show("注册未完成，请联系管理员核对申请状态。", "ComfyUI"); }
        return 1;
    }
}
