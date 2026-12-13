import os, re, secrets, struct, subprocess, zipfile, zlib
from pathlib import Path

PREFIX = Path('/data/data/com.termux/files/usr/bin')
SDK = Path('/data/data/com.termux/files/home/android-sdk/platforms/android-35/android.jar')
MANIFEST = '''<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.eslam.studiogreeting" android:versionCode="1" android:versionName="1.0">
<uses-sdk android:minSdkVersion="23" android:targetSdkVersion="35"/>
<application android:icon="@drawable/ic_launcher" android:label="Studio Greeting" android:allowBackup="false" android:supportsRtl="true" android:theme="@android:style/Theme.Material.Light.NoActionBar">
<activity android:name=".MainActivity" android:exported="true"><intent-filter><action android:name="android.intent.action.MAIN"/><category android:name="android.intent.category.LAUNCHER"/></intent-filter></activity>
</application></manifest>'''
JAVA_GREETING = '''package com.eslam.studiogreeting;
import android.app.Activity;
import android.os.Bundle;
import android.view.Gravity;
import android.view.View;
import android.widget.LinearLayout;
import android.widget.TextView;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;

public final class MainActivity extends Activity {
    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setGravity(Gravity.CENTER);
        layout.setPadding(24,24,24,24);
        TextView greeting = new TextView(this);
        greeting.setGravity(Gravity.CENTER);
        greeting.setTextDirection(View.TEXT_DIRECTION_RTL);
        greeting.setTextSize(30);
        try (InputStream in = getAssets().open("greeting.txt")) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] bytes = new byte[256]; int n;
            while ((n = in.read(bytes)) >= 0) out.write(bytes,0,n);
            greeting.setText(out.toString("UTF-8"));
        } catch (Exception ignored) { greeting.setText("أهلا إسلام"); }
        layout.addView(greeting);
        setContentView(layout);
    }
    @Override protected void onStop() {
        super.onStop();
    }
}'''

def build(folder, greeting, package_id="com.eslam.studiogreeting", app_name="Studio Greeting", webview=False, icon_png=None):
    folder = Path(folder)
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){1,8}', package_id): raise ValueError('Invalid Android package id')
    if not app_name or len(app_name) > 50 or any(not c.isprintable() for c in app_name): raise ValueError('Invalid app name')
    if not greeting or len(greeting) > 100 or any(not c.isprintable() for c in greeting): raise ValueError('Invalid app text')
    def run(tool, *args, env=None):
        subprocess.run([str(PREFIX/tool), *map(str,args)], cwd=folder, env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=25)
    for name in ('classes','dex','assets'):
        (folder/name).mkdir()
    (folder/'AndroidManifest.xml').write_text(MANIFEST.replace('com.eslam.studiogreeting', package_id).replace('Studio Greeting', app_name.replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('"','&quot;')), encoding='utf-8')
    java_src = (JAVA_WEBVIEW if webview else JAVA_GREETING)
    (folder/'MainActivity.java').write_text(java_src.replace('com.eslam.studiogreeting', package_id), encoding='utf-8')
    (folder/('assets/studio_url.txt' if webview else 'assets/greeting.txt')).write_text(greeting, encoding='utf-8')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){1,8}', package_id): raise ValueError('Invalid Android package id')
    if not app_name or len(app_name) > 50 or any(not c.isprintable() for c in app_name): raise ValueError('Invalid app name')
    run('javac','-encoding','UTF-8','--release','8','-classpath',SDK,'-d','classes','MainActivity.java')
    class_files = sorted(str(p.relative_to(folder)) for p in (folder / 'classes').rglob('*.class'))
    run('d8','--min-api','23','--lib',SDK,'--output','dex',*class_files)
    link_args = []
    if icon_png and os.path.exists(icon_png):
        (folder/'res/drawable').mkdir(parents=True)
        (folder/'res/drawable/ic_launcher.png').write_bytes(Path(icon_png).read_bytes())
        run('aapt2','compile','--dir','res','-o','icon.zip')
        link_args = ['icon.zip']
    run('aapt2','link','-I',SDK,'--manifest','AndroidManifest.xml','-A','assets',*link_args,'-o','resources.apk')
    _write_aligned_apk(folder/'resources.apk', folder/'dex/classes.dex', folder/'unsigned.apk')
    env = dict(os.environ, STUDIO_SIGNING_PASSWORD=secrets.token_urlsafe(32))
    run('keytool','-genkeypair','-alias','studio','-keystore','signing.p12','-storetype','PKCS12','-storepass:env','STUDIO_SIGNING_PASSWORD','-keypass:env','STUDIO_SIGNING_PASSWORD','-keyalg','RSA','-keysize','3072','-validity','10000','-dname','CN=' + app_name,env=env)
    run('apksigner','sign','--ks','signing.p12','--ks-key-alias','studio','--ks-pass','env:STUDIO_SIGNING_PASSWORD','--v4-signing-enabled','false','--out','App.apk','unsigned.apk',env=env)
    run('apksigner','verify','App.apk')
    _verify_packaging(folder/'App.apk')
    return folder/'App.apk'


JAVA_WEBVIEW = '''package com.eslam.studiogreeting;
import android.app.Activity;
import android.os.Bundle;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;

public final class MainActivity extends Activity {
    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        // The app is a window onto the Studio page served by the phone itself.
        String url = "http://127.0.0.1:8090/";
        try (InputStream in = getAssets().open("studio_url.txt")) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] bytes = new byte[256]; int n;
            while ((n = in.read(bytes)) >= 0) out.write(bytes, 0, n);
            url = out.toString("UTF-8").trim();
        } catch (Exception ignored) { }
        WebView web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        web.clearCache(true);
        web.setWebViewClient(new WebViewClient() {
            @Override public void onReceivedError(WebView v, android.webkit.WebResourceRequest req, android.webkit.WebResourceError err) {
                // Retry only the main page, with a fresh URL so no stale cache entry is reused.
                if (!req.isForMainFrame()) return;
                final String base = req.getUrl().toString().split("[?]")[0];
                v.postDelayed(new Runnable() { public void run() { v.loadUrl(base + "?t=" + System.currentTimeMillis()); } }, 2000);
            }
        });
        setContentView(web);
        web.loadUrl(url);
    }
}'''


ALIGN = 4


def _write_aligned_apk(base_apk, dex_path, out_path):
    # Android rejects an app targeting R+ unless resources.arsc is stored uncompressed and
    # 4-byte aligned, so the entries are laid out here with explicit alignment padding.
    entries = []
    with zipfile.ZipFile(base_apk) as src:
        for info in src.infolist():
            entries.append((info.filename, src.read(info.filename), info.compress_type))
    entries.append(('classes.dex', Path(dex_path).read_bytes(), zipfile.ZIP_DEFLATED))
    central = []
    off = 0
    with open(out_path, 'wb') as out:
        for name, data, ctype in entries:
            nb = name.encode('utf-8')
            if ctype == zipfile.ZIP_STORED:
                method, payload = 0, data
            else:
                method = 8
                co = zlib.compressobj(9, zlib.DEFLATED, -15)
                payload = co.compress(data) + co.flush()
            crc = zlib.crc32(data) & 0xFFFFFFFF
            need = (-(off + 30 + len(nb))) % ALIGN
            extra = b''
            if need:
                padlen = need if need >= 4 else need + ALIGN
                extra = struct.pack('<HH', 0xD935, padlen - 4) + b'\x00' * (padlen - 4)
            out.write(struct.pack('<IHHHHHIIIHH', 0x04034B50, 20, 0, method, 0, 0x21,
                                  crc, len(payload), len(data), len(nb), len(extra)))
            out.write(nb)
            out.write(extra)
            out.write(payload)
            central.append((name, method, crc, len(payload), len(data), off, extra))
            off += 30 + len(nb) + len(extra) + len(payload)
        cd_off = off
        cd = []
        for name, method, crc, csize, usize, hdr_off, extra in central:
            nb = name.encode('utf-8')
            cd.append(struct.pack('<IHHHHHHIIIHHHHHII', 0x02014B50, 20, 20, 0, method, 0, 0x21,
                                  crc, csize, usize, len(nb), len(extra), 0, 0, 0, 0, hdr_off) + nb + extra)
        for record in cd:
            out.write(record)
        out.write(struct.pack('<IHHHHIIH', 0x06054B50, 0, 0, len(cd), len(cd),
                              sum(len(r) for r in cd), cd_off, 0))


def _verify_packaging(apk):
    apk = Path(apk)
    raw = apk.read_bytes()
    with zipfile.ZipFile(apk) as z:
        if z.testzip() is not None:
            raise ValueError('APK zip integrity check failed')
        arsc = next((i for i in z.infolist() if i.filename == 'resources.arsc'), None)
        if arsc is None:
            raise ValueError('APK has no resources.arsc')
        fnlen, extralen = struct.unpack('<HH', raw[arsc.header_offset + 26:arsc.header_offset + 30])
        offset = arsc.header_offset + 30 + fnlen + extralen
        if arsc.compress_type != zipfile.ZIP_STORED or offset % ALIGN:
            raise ValueError('resources.arsc is not stored and 4-byte aligned')
