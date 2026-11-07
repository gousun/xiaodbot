using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

[assembly:AssemblyTitle("小D控制台")]
[assembly:AssemblyProduct("小D控制台")]
[assembly:AssemblyVersion("1.0.111.0")]

namespace SpheribotDesktop {
    static class Program {
        internal static string Project, Cache, Logs;
        internal static bool NoBrowser, Preview;
        internal static EventWaitHandle Activate;
        internal static JavaScriptSerializer Json = new JavaScriptSerializer();
        [STAThread]
        static void Main(string[] args) {
            Application.EnableVisualStyles(); Application.SetCompatibleTextRenderingDefault(false);
            string folder=AppDomain.CurrentDomain.BaseDirectory;
            for(int i=0;i<args.Length;i++) {
                if(args[i]=="--project-dir" && i+1<args.Length)folder=args[++i];
                else if(args[i]=="--no-browser")NoBrowser=true;
                else if(args[i]=="--preview-animation")Preview=true;
            }
            Project=File.Exists(Path.Combine(folder,"service.py"))?Path.GetFullPath(folder):Path.GetFullPath(Path.Combine(folder,"software","pc"));
            if(!File.Exists(Path.Combine(Project,"service.py"))) {
                MessageBox.Show("请把小D控制台.exe放在项目根目录，与software文件夹放在一起。\n启动器需要项目中现有的Python环境和配置。","小D控制台",MessageBoxButtons.OK,MessageBoxIcon.Information);return;
            }
            string tag=Hash(Encoding.UTF8.GetBytes(Project.ToLowerInvariant())).Substring(0,16);
            Cache=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"spheribot","desktop",tag);
            Logs=Path.Combine(Cache,"logs");Directory.CreateDirectory(Logs);
            // Visual preview never acquires or activates the production instance.
            if(Preview){Application.Run(new StartupForm());return;}
            bool created;
            using(var mutex=new Mutex(true,"Local\\SpheribotDesktop-"+tag,out created)) {
                Activate=new EventWaitHandle(false,EventResetMode.AutoReset,"Local\\SpheribotDesktopActivate-"+tag);
                if(!created){Activate.Set();Activate.Dispose();return;}
                try {Application.Run(new StartupForm());}
                finally {Activate.Dispose();mutex.ReleaseMutex();}
            }
        }
        internal static string Hash(byte[] data) {
            using(var hash=SHA256.Create())return BitConverter.ToString(hash.ComputeHash(data)).Replace("-","").ToLowerInvariant();
        }
        internal static string ExtractWeb() {
            using(var input=Assembly.GetExecutingAssembly().GetManifestResourceStream("Spheribot.Web.zip"))
            using(var memory=new MemoryStream()) {
                input.CopyTo(memory);byte[] data=memory.ToArray();string path=Path.Combine(Cache,"web",Hash(data).Substring(0,16));
                Directory.CreateDirectory(path);
                using(var zip=new ZipArchive(new MemoryStream(data),ZipArchiveMode.Read)) {
                    string prefix=Path.GetFullPath(path)+Path.DirectorySeparatorChar;
                    foreach(var entry in zip.Entries) {
                        string target=Path.GetFullPath(Path.Combine(path,entry.FullName.Replace('/',Path.DirectorySeparatorChar)));
                        if(!target.StartsWith(prefix,StringComparison.OrdinalIgnoreCase))throw new InvalidDataException("Invalid web resource path");
                        Directory.CreateDirectory(Path.GetDirectoryName(target));
                        using(var content=entry.Open())using(var output=File.Create(target))content.CopyTo(output);
                    }
                }
                using(var bootstrap=Assembly.GetExecutingAssembly().GetManifestResourceStream("Spheribot.Runtime.py"))
                using(var output=File.Create(Path.Combine(Cache,"desktop_runtime.py")))bootstrap.CopyTo(output);
                return path;
            }
        }
        internal static string Quote(string value) {return "\""+value.Replace("\"","\\\"")+"\"";}
        internal static Icon LoadIcon(Size size) {
            using(var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream("Spheribot.Icon.ico"))
            using(var icon=new Icon(stream,size))return (Icon)icon.Clone();
        }
        internal static void OpenConsole() {Process.Start(new ProcessStartInfo("http://127.0.0.1:8080/"){UseShellExecute=true});}
    }

    sealed class BootCanvas : Control {
        readonly System.Windows.Forms.Timer frames=new System.Windows.Forms.Timer();
        readonly Stopwatch elapsed=new Stopwatch();
        readonly Font mono=new Font("Consolas",9),caption=new Font("Microsoft YaHei UI",8);
        ProgressBarStyle style=ProgressBarStyle.Marquee;
        internal string Caption="启动序列";
        internal ProgressBarStyle Style {get{return style;}set{style=value;Sync();Invalidate();}}
        internal BootCanvas() {
            SetStyle(ControlStyles.UserPaint|ControlStyles.AllPaintingInWmPaint|ControlStyles.OptimizedDoubleBuffer|ControlStyles.ResizeRedraw,true);
            BackColor=Color.Black;TabStop=false;AccessibleName="线框核心启动动画";AccessibleRole=AccessibleRole.Graphic;
            frames.Interval=33;frames.Tick+=(s,e)=>Invalidate();
        }
        internal void Restart(){elapsed.Reset();Caption="启动序列";Style=ProgressBarStyle.Marquee;}
        void Sync(){if(frames==null)return;if(Visible&&style==ProgressBarStyle.Marquee){elapsed.Start();frames.Start();}else{elapsed.Stop();frames.Stop();}}
        protected override void OnVisibleChanged(EventArgs e){base.OnVisibleChanged(e);Sync();}
        protected override void Dispose(bool disposing){if(disposing){frames.Dispose();mono.Dispose();caption.Dispose();}base.Dispose(disposing);}
        static PointF Project(double x,double y,double z,double spin,out double depth) {
            double xx=x*Math.Cos(spin)+z*Math.Sin(spin),zz=z*Math.Cos(spin)-x*Math.Sin(spin);
            double yy=y*Math.Cos(-.28)-zz*Math.Sin(-.28);zz=y*Math.Sin(-.28)+zz*Math.Cos(-.28);
            double scale=80*2.8/(2.8-zz*.35);depth=zz;
            return new PointF((float)(320+xx*scale),(float)(179+yy*scale));
        }
        static void Curve(Graphics g,Func<double,double[]> shape,double spin,Pen back,Pen mid,Pen front) {
            PointF previous=PointF.Empty;double previousDepth=0;
            for(int i=0;i<=80;i++) {
                double[] p=shape(i*Math.PI*2/80);double depth;PointF next=Project(p[0],p[1],p[2],spin,out depth);
                if(i>0){double d=(depth+previousDepth)/2;g.DrawLine(d<-.15?back:d<.4?mid:front,previous,next);}
                previous=next;previousDepth=depth;
            }
        }
        static void Orbit(Graphics g,Pen dim,Pen light,float angle,float width,float height,float phase) {
            var state=g.Save();g.TranslateTransform(320,179);g.RotateTransform(angle);
            g.DrawEllipse(dim,-width/2,-height/2,width,height);
            g.DrawArc(light,-width/2,-height/2,width,height,phase,46);g.Restore(state);
        }
        protected override void OnPaint(PaintEventArgs e) {
            base.OnPaint(e);Graphics g=e.Graphics;g.Clear(Color.Black);
            g.ScaleTransform(ClientSize.Width/640f,ClientSize.Height/420f);g.SmoothingMode=SmoothingMode.AntiAlias;
            double t=elapsed.Elapsed.TotalSeconds;
            using(var faint=new Pen(Color.FromArgb(30,30,30)))
            using(var dim=new Pen(Color.FromArgb(65,65,65)))
            using(var mid=new Pen(Color.FromArgb(132,132,132)))
            using(var white=new Pen(Color.FromArgb(238,238,238),1.1f))
            using(var dots=new SolidBrush(Color.FromArgb(43,43,43)))
            using(var text=new SolidBrush(Color.FromArgb(160,160,160))) {
                for(int x=32;x<620;x+=24)for(int y=76;y<300;y+=24)g.FillRectangle(dots,x,y,1,1);
                // Open corner brackets, not a heavy enclosing panel.
                foreach(Point p in new[]{new Point(16,16),new Point(624,16),new Point(16,404),new Point(624,404)}) {
                    int dx=p.X<320?1:-1,dy=p.Y<210?1:-1;
                    g.DrawLine(mid,p.X,p.Y,p.X+dx*18,p.Y);g.DrawLine(mid,p.X,p.Y,p.X,p.Y+dy*18);
                }
                g.DrawString(style==ProgressBarStyle.Marquee?Caption:"待命",caption,text,490,28);
                g.DrawString(elapsed.Elapsed.ToString(@"mm\:ss"),mono,Brushes.White,557,27);
                g.DrawLine(faint,30,58,610,58);
                // Concentric reticle and counter-rotating orbital paths.
                for(int i=0;i<72;i++) {
                    double a=i*Math.PI/36;double r=i%6==0?119:123;
                    g.DrawLine(i%6==0?mid:dim,(float)(320+Math.Cos(a)*r),(float)(179+Math.Sin(a)*r),(float)(320+Math.Cos(a)*126),(float)(179+Math.Sin(a)*126));
                }
                Orbit(g,dim,white,24,254,82,(float)(t*34));
                Orbit(g,faint,mid,-38,226,112,(float)(180-t*22));
                for(int i=-3;i<=3;i++) {
                    double y=i*.23,r=Math.Sqrt(1-y*y);
                    Curve(g,a=>new[]{r*Math.Cos(a),y,r*Math.Sin(a)},t*.23,dim,mid,white);
                }
                for(int i=0;i<8;i++) {
                    double longitude=i*Math.PI/8;
                    Curve(g,a=>new[]{Math.Cos(a)*Math.Cos(longitude),Math.Sin(a),Math.Cos(a)*Math.Sin(longitude)},t*.23,dim,mid,white);
                }
                // A small robot face anchors the abstract wireframe to little D.
                g.FillEllipse(Brushes.Black,288,158,64,42);
                using(var eyes=new Pen(Color.White,3)) {
                    float blink=t%4.7>4.55?1:8;
                    g.DrawLine(eyes,304,174-blink/2,304,174+blink/2);
                    g.DrawLine(eyes,336,174-blink/2,336,174+blink/2);
                }
                g.DrawLine(mid,314,189,326,189);
                double scan=-78+(t%3.4)/3.4*156;double half=Math.Sqrt(Math.Max(0,80*80-scan*scan));
                g.DrawLine(mid,(float)(320-half),(float)(179+scan),(float)(320+half),(float)(179+scan));
                // Side leaders and quiet scale marks provide the HUD silhouette.
                g.DrawLines(dim,new[]{new Point(36,139),new Point(132,139),new Point(159,166),new Point(180,166)});
                g.DrawLines(dim,new[]{new Point(460,212),new Point(483,212),new Point(510,239),new Point(604,239)});
                for(int i=0;i<5;i++){g.DrawLine(i==((int)t%5)?white:dim,36+i*9,151,40+i*9,151);g.DrawLine(dim,566+i*9,227,570+i*9,227);}
                g.DrawLine(dim,30,357,610,357);
                if(style==ProgressBarStyle.Marquee) {
                    var clip=g.Save();g.SetClip(new Rectangle(30,352,580,10));
                    float x=(float)((t%2.4)/2.4*740)-130;
                    using(var beam=new Pen(Color.White,2))g.DrawLine(beam,30+x,357,140+x,357);
                    g.Restore(clip);
                }
            }
        }
    }

    sealed class StartupForm : Form {
        readonly Label heading=new Label(),detail=new Label();
        readonly BootCanvas progress=new BootCanvas();
        readonly Button cancel=new Button(),retry=new Button(),logs=new Button();
        readonly NotifyIcon tray=new NotifyIcon();
        readonly Icon windowIcon=Program.LoadIcon(SystemInformation.IconSize),notificationIcon=Program.LoadIcon(SystemInformation.SmallIconSize);
        bool iconsDisposed;
        readonly System.Windows.Forms.Timer clock=new System.Windows.Forms.Timer();
        readonly System.Windows.Forms.Timer previewTimer=new System.Windows.Forms.Timer();
        [DllImport("user32.dll")]static extern bool ReleaseCapture();
        [DllImport("user32.dll")]static extern IntPtr SendMessage(IntPtr window,int message,IntPtr first,IntPtr second);
        Process runtime;bool ready,allowClose,failed;volatile bool stopping,starting;int seconds;
        RegisteredWaitHandle activation;
        internal StartupForm() {
            Text="小D控制台";ClientSize=new Size(640,420);FormBorderStyle=FormBorderStyle.None;
            Icon=windowIcon;
            MaximizeBox=false;StartPosition=FormStartPosition.CenterScreen;BackColor=Color.Black;
            Font=new Font("Microsoft YaHei UI",10);AutoScaleMode=AutoScaleMode.Dpi;
            AutoScaleDimensions=new SizeF(96,96);
            heading.Text="小D控制台";heading.Font=new Font(Font.FontFamily,13,FontStyle.Bold);heading.ForeColor=Color.White;heading.BackColor=Color.Black;heading.SetBounds(30,23,360,29);
            detail.Text="正在准备启动…";detail.ForeColor=Color.FromArgb(208,208,208);detail.BackColor=Color.Black;detail.SetBounds(30,311,580,41);
            progress.Dock=DockStyle.Fill;
            cancel.Text="取消启动";cancel.SetBounds(502,373,108,28);cancel.Click+=(s,e)=>StopOrClose();
            retry.Text="重新启动";retry.SetBounds(380,373,108,28);retry.Visible=false;retry.Click+=(s,e)=>StartRuntime();
            logs.Text="查看日志";logs.SetBounds(30,373,108,28);logs.Click+=(s,e)=>Process.Start(new ProcessStartInfo(Program.Logs){UseShellExecute=true});
            foreach(Button button in new[]{cancel,retry,logs}) {
                button.FlatStyle=FlatStyle.Flat;button.BackColor=Color.Black;button.ForeColor=Color.White;
                button.FlatAppearance.BorderColor=Color.FromArgb(88,88,88);button.FlatAppearance.MouseOverBackColor=Color.FromArgb(32,32,32);button.FlatAppearance.MouseDownBackColor=Color.FromArgb(56,56,56);
                button.Font=new Font(Font.FontFamily,9);
            }
            logs.TabIndex=0;retry.TabIndex=1;cancel.TabIndex=2;CancelButton=cancel;
            Controls.AddRange(new Control[]{progress,heading,detail,cancel,retry,logs});
            progress.SendToBack();
            MouseEventHandler drag=(s,e)=>{if(e.Button==MouseButtons.Left){ReleaseCapture();SendMessage(Handle,0xA1,new IntPtr(2),IntPtr.Zero);}};
            MouseDown+=drag;progress.MouseDown+=drag;heading.MouseDown+=drag;detail.MouseDown+=drag;
            tray.Icon=notificationIcon;tray.Text="小D控制台";
            var menu=new ContextMenuStrip();menu.Items.Add("打开控制台",null,(s,e)=>Program.OpenConsole());
            menu.Items.Add("查看日志",null,(s,e)=>Process.Start(new ProcessStartInfo(Program.Logs){UseShellExecute=true}));
            menu.Items.Add("关闭服务并退出",null,(s,e)=>StopOrClose());tray.ContextMenuStrip=menu;
            tray.DoubleClick+=(s,e)=>ShowOrOpen();
            clock.Interval=1000;clock.Tick+=(s,e)=>{seconds++;if(!ready&&!failed&&!stopping)Text="小D控制台 · 启动中 "+seconds+"秒";};
            Shown+=(s,e)=>{
                if(Program.Activate!=null)activation=ThreadPool.RegisterWaitForSingleObject(Program.Activate,(o,t)=>Post(ShowOrOpen),null,-1,false);
                if(Program.Preview){clock.Start();previewTimer.Interval=6000;previewTimer.Tick+=(a,b)=>{previewTimer.Stop();allowClose=true;Close();};previewTimer.Start();}
                else StartRuntime();
            };
            FormClosing+=(s,e)=>{if(allowClose)return;e.Cancel=true;if(ready){Hide();tray.Visible=true;}else StopOrClose();};
            FormClosed+=(s,e)=>{clock.Dispose();previewTimer.Dispose();tray.Dispose();if(activation!=null)activation.Unregister(null);};
        }
        void Post(Action action){if(!IsDisposed&&IsHandleCreated)try{BeginInvoke(action);}catch(InvalidOperationException){}}
        protected override void Dispose(bool disposing) {
            base.Dispose(disposing);
            if(disposing&&!iconsDisposed){iconsDisposed=true;windowIcon.Dispose();notificationIcon.Dispose();}
        }
        void State(string state,Dictionary<string,object> extra=null) {
            var data=extra??new Dictionary<string,object>();data["state"]=state;data["launcher_pid"]=Process.GetCurrentProcess().Id;
            try{File.WriteAllText(Path.Combine(Program.Cache,"state.json"),Program.Json.Serialize(data),new UTF8Encoding(false));}catch(IOException){}
        }
        void StartRuntime() {
            if(Program.Preview)return;
            if(runtime!=null&&!runtime.HasExited)return;
            failed=false;ready=false;stopping=false;starting=true;seconds=0;retry.Visible=false;cancel.Enabled=true;cancel.Text="取消启动";
            detail.Text="正在准备内置网页…";progress.Restart();clock.Start();State("starting");
            Task.Run(()=>{
                try {
                    string web=Program.ExtractWeb();string python=Path.Combine(Program.Project,".venv-win","Scripts","python.exe");
                    if(stopping)return;
                    if(!File.Exists(python)){Post(()=>ShowError("缺少项目的Python环境，请恢复software\\pc\\.venv-win。"));return;}
                    var info=new ProcessStartInfo(python,"-X utf8 -u "+Program.Quote(Path.Combine(Program.Cache,"desktop_runtime.py"))+" --project-dir "+Program.Quote(Program.Project)+" --web-root "+Program.Quote(web)+" --log-dir "+Program.Quote(Program.Logs));
                    info.WorkingDirectory=Program.Project;info.UseShellExecute=false;info.CreateNoWindow=true;info.WindowStyle=ProcessWindowStyle.Hidden;
                    info.RedirectStandardOutput=true;info.RedirectStandardError=true;info.RedirectStandardInput=true;
                    info.StandardOutputEncoding=Encoding.UTF8;info.StandardErrorEncoding=Encoding.UTF8;
                    info.EnvironmentVariables["PYTHONUTF8"]="1";info.EnvironmentVariables["PYTHONIOENCODING"]="utf-8";
                    runtime=new Process(){StartInfo=info,EnableRaisingEvents=true};
                    runtime.OutputDataReceived+=(s,e)=>{if(e.Data!=null)HandleEvent(e.Data);};
                    runtime.ErrorDataReceived+=(s,e)=>{if(e.Data!=null)try{string path=Path.Combine(Program.Logs,"launcher-errors.log");if(!File.Exists(path)||new FileInfo(path).Length<1024*1024)File.AppendAllText(path,e.Data+Environment.NewLine,Encoding.UTF8);}catch(IOException){}};
                    runtime.Exited+=(s,e)=>Post(()=>{if(stopping){allowClose=true;Close();}else if(!failed){clock.Stop();tray.Visible=false;ready=false;progress.Style=ProgressBarStyle.Blocks;detail.Text="服务已关闭，可重新启动。";retry.Visible=true;cancel.Text="退出";State("stopped");Show();}});
                    runtime.Start();runtime.BeginOutputReadLine();runtime.BeginErrorReadLine();
                    if(stopping)runtime.StandardInput.WriteLine("cancel");
                }catch(Exception){Post(()=>ShowError("启动失败，请查看日志；已有配置不会被覆盖。"));}
                finally {starting=false;if(stopping&&(runtime==null||runtime.HasExited))Post(()=>{allowClose=true;Close();});}
            });
        }
        void HandleEvent(string line) {
            Dictionary<string,object> data;
            try{data=Program.Json.Deserialize<Dictionary<string,object>>(line);}catch(ArgumentException){return;}
            if(!data.ContainsKey("event"))return;string name=Convert.ToString(data["event"]);
            Post(()=>{
                if(name=="progress"){
                    string stage=Convert.ToString(data["stage"]);
                    detail.Text=stage=="model"?"正在加载本地模型…":stage=="service"?"正在启动服务，等待控制台就绪…":"正在检查环境与服务身份…";
                }else if(name=="ready"){
                    if(stopping)return;
                    ready=true;clock.Stop();progress.Style=ProgressBarStyle.Blocks;Text="小D控制台";detail.Text="服务已就绪。";cancel.Text="关闭服务";State("ready",data);
                    tray.Visible=true;if(!Program.NoBrowser)Program.OpenConsole();Hide();
                }else if(name=="error"){
                    string code=Convert.ToString(data["code"]);
                    ShowError(code=="port_conflict"||code=="device_port_conflict"?"端口被其他程序占用，未结束任何未知进程。":code=="project_missing"?"项目配置或服务代码缺失，请恢复原有文件。":code=="service_not_ready"?"服务未在90秒内就绪，请查看日志。":"启动或关闭未完成，请查看日志。");
                }else if(name=="stopped")State("stopped",data);
            });
        }
        void ShowError(string text){failed=true;ready=false;clock.Stop();progress.Style=ProgressBarStyle.Blocks;detail.Text=text;retry.Visible=true;cancel.Text="退出";tray.Visible=false;State("error");Show();Activate();}
        void ShowOrOpen(){if(ready&&!Program.NoBrowser)Program.OpenConsole();else{Show();WindowState=FormWindowState.Normal;Activate();}}
        void StopOrClose(){
            if(Program.Preview){allowClose=true;Close();return;}
            if(!starting&&(runtime==null||runtime.HasExited)){allowClose=true;Close();return;}
            stopping=true;cancel.Enabled=false;retry.Visible=false;detail.Text=ready?"正在关闭服务…":"正在取消启动…";Show();
            progress.Restart();progress.Caption=ready?"关闭序列":"取消序列";
            if(runtime==null)return;
            try{runtime.StandardInput.WriteLine(ready?"stop":"cancel");runtime.StandardInput.Flush();}catch(IOException){}catch(InvalidOperationException){}
        }
    }
}
