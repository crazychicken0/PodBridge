package com.podbridge.app;

import android.app.AlertDialog;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.ClipData;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.graphics.Typeface;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;

import androidx.appcompat.app.AppCompatActivity;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import com.podbridge.app.usb.IpodUsb;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;

public class MainActivity extends AppCompatActivity {
    static final String ACTION_PERMISSION = "com.podbridge.app.USB_PERMISSION";
    static final int PICK = 41;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private PyObject py;
    private UsbManager usbMgr;
    private volatile IpodUsb ipod;
    private boolean ready, connecting;

    private TextView ipodText, libText, statusText, logText;
    private EditText input;
    private Button btnConnect, btnAdd, btnFiles, btnSync, btnStop;
    private ProgressBar bar;
    private ScrollView logScroll;
    private String lastBusy = "";

    private final BroadcastReceiver receiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context c, Intent i) {
            String a = i.getAction();
            if (ACTION_PERMISSION.equals(a)) {
                UsbDevice d = i.getParcelableExtra(UsbManager.EXTRA_DEVICE);
                if (d != null && i.getBooleanExtra(UsbManager.EXTRA_PERMISSION_GRANTED, false)) openIpod(d);
                else {
                    connecting = false;
                    ipodText.setText("USB permission was refused.");
                }
            } else if (UsbManager.ACTION_USB_DEVICE_DETACHED.equals(a)) {
                disconnect("iPod unplugged.");
            }
        }
    };

    private int dp(int v) {
        return (int) (v * getResources().getDisplayMetrics().density);
    }

    private Button button(String text, View.OnClickListener l) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setOnClickListener(l);
        return b;
    }

    private TextView label(String text, int sp, boolean bold) {
        TextView t = new TextView(this);
        t.setText(text);
        t.setTextSize(sp);
        if (bold) t.setTypeface(Typeface.DEFAULT_BOLD);
        return t;
    }

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        usbMgr = (UsbManager) getSystemService(Context.USB_SERVICE);
        JsRunner.init(this);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(16), dp(24), dp(16), dp(16));

        root.addView(label("PodBridge", 26, true));

        ipodText = label("No iPod connected.", 15, false);
        ipodText.setPadding(0, dp(12), 0, dp(4));
        root.addView(ipodText);
        btnConnect = button("Connect iPod", v -> connect());
        btnConnect.setOnLongClickListener(v -> {
            guidDialog();
            return true;
        });
        root.addView(btnConnect);

        TextView h2 = label("Add music", 18, true);
        h2.setPadding(0, dp(20), 0, dp(4));
        root.addView(h2);
        input = new EditText(this);
        input.setHint("YouTube, YouTube Music or Spotify link, or \"artist - title\"");
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setSingleLine(false);
        input.setMaxLines(3);
        root.addView(input);
        LinearLayout row = new LinearLayout(this);
        btnAdd = button("Download", v -> download());
        btnFiles = button("Add files…", v -> pickFiles());
        row.addView(btnAdd, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1));
        row.addView(btnFiles, new LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1));
        root.addView(row);

        libText = label("Library: starting…", 15, false);
        libText.setPadding(0, dp(16), 0, dp(4));
        root.addView(libText);

        btnSync = button("Sync to iPod", v -> sync());
        root.addView(btnSync);
        btnStop = button("Stop", v -> call("cancel"));
        btnStop.setVisibility(View.GONE);
        root.addView(btnStop);

        bar = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        bar.setMax(1000);
        bar.setVisibility(View.GONE);
        root.addView(bar);
        statusText = label("", 14, false);
        root.addView(statusText);

        logText = new TextView(this);
        logText.setTextSize(12);
        logText.setTypeface(Typeface.MONOSPACE);
        logText.setPadding(0, dp(8), 0, 0);
        logScroll = new ScrollView(this);
        logScroll.addView(logText);
        root.addView(logScroll, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1));

        setContentView(root);
        enable();

        IntentFilter f = new IntentFilter(ACTION_PERMISSION);
        f.addAction(UsbManager.ACTION_USB_DEVICE_DETACHED);
        if (Build.VERSION.SDK_INT >= 33) registerReceiver(receiver, f, Context.RECEIVER_NOT_EXPORTED);
        else registerReceiver(receiver, f);

        new Thread(() -> {
            try {
                if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
                py = Python.getInstance().getModule("pbandroid");
                File lib = new File(getExternalFilesDir(null), "Music");
                lib.mkdirs();
                py.callAttr("init", getFilesDir().getAbsolutePath(), lib.getAbsolutePath());
                ready = true;
                call("rescan");
            } catch (Throwable t) {
                ui.post(() -> logText.setText("Startup failed: " + t));
            }
        }, "py-init").start();
        ui.post(poll);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        unregisterReceiver(receiver);
        ui.removeCallbacks(poll);
    }

    // ------------------------------------------------------------------ python calls
    private PyObject call(String fn, Object... args) {
        if (py == null) return null;
        try {
            return py.callAttr(fn, args);
        } catch (Throwable t) {
            ui.post(() -> statusText.setText("Error: " + t.getMessage()));
            return null;
        }
    }

    private final Runnable poll = new Runnable() {
        @Override
        public void run() {
            if (ready) {
                new Thread(() -> {
                    PyObject r = call("status");
                    if (r != null) {
                        final String s = r.toString();
                        ui.post(() -> render(s));
                    }
                }).start();
            }
            ui.postDelayed(this, 700);
        }
    };

    private void render(String json) {
        try {
            JSONObject s = new JSONObject(json);
            String busy = s.getString("busy");
            JSONArray log = s.getJSONArray("log");
            StringBuilder sb = new StringBuilder();
            for (int i = Math.max(0, log.length() - 60); i < log.length(); i++) sb.append(log.getString(i)).append('\n');
            boolean atEnd = !logText.getText().toString().contentEquals(sb);
            logText.setText(sb);
            if (atEnd) logScroll.post(() -> logScroll.fullScroll(View.FOCUS_DOWN));
            boolean working = !busy.isEmpty();
            getWindow().setFlags(working ? WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON : 0, WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            long total = s.getLong("total"), done = s.getLong("done");
            if (working) {
                bar.setVisibility(View.VISIBLE);
                bar.setIndeterminate(total <= 0);
                if (total > 0) bar.setProgress((int) (1000.0 * done / total));
                String cur = s.getString("current");
                statusText.setText(s.getString("phase") + (cur.isEmpty() ? "" : ": " + cur));
            } else {
                bar.setVisibility(View.GONE);
                if (!lastBusy.isEmpty()) {
                    statusText.setText("");
                    refreshLibrary();
                }
            }
            lastBusy = busy;
            btnStop.setVisibility(working ? View.VISIBLE : View.GONE);
            enable();
        } catch (Exception ignored) {
        }
    }

    private void enable() {
        boolean idle = ready && lastBusy.isEmpty();
        btnAdd.setEnabled(idle);
        btnFiles.setEnabled(idle);
        btnSync.setEnabled(idle && ipod != null);
        btnConnect.setEnabled(!connecting);
    }

    private void refreshLibrary() {
        new Thread(() -> {
            PyObject r = call("library_summary");
            if (r == null) return;
            try {
                JSONObject o = new JSONObject(r.toString());
                JSONArray rec = o.getJSONArray("recent");
                StringBuilder sb = new StringBuilder("Library: " + o.getInt("count") + " songs");
                if (rec.length() > 0) sb.append("\nLatest: ").append(rec.getString(0));
                ui.post(() -> libText.setText(sb));
            } catch (Exception ignored) {
            }
        }).start();
    }

    // ------------------------------------------------------------------ actions
    private void download() {
        String t = input.getText().toString().trim();
        if (t.isEmpty()) return;
        input.setText("");
        lastBusy = "x";
        new Thread(() -> call("add_music", t)).start();
    }

    private void pickFiles() {
        Intent i = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        i.addCategory(Intent.CATEGORY_OPENABLE);
        i.setType("audio/*");
        i.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        startActivityForResult(i, PICK);
    }

    @Override
    protected void onActivityResult(int req, int res, Intent data) {
        super.onActivityResult(req, res, data);
        if (req != PICK || res != RESULT_OK || data == null) return;
        final java.util.List<Uri> uris = new java.util.ArrayList<>();
        if (data.getClipData() != null) {
            ClipData cd = data.getClipData();
            for (int i = 0; i < cd.getItemCount(); i++) uris.add(cd.getItemAt(i).getUri());
        } else if (data.getData() != null) uris.add(data.getData());
        new Thread(() -> {
            File dir = new File(new File(getExternalFilesDir(null), "Music"), "Imported");
            dir.mkdirs();
            int n = 0;
            for (Uri u : uris) {
                try {
                    String name = "song" + System.currentTimeMillis() + ".mp3";
                    try (android.database.Cursor c = getContentResolver().query(u, null, null, null, null)) {
                        if (c != null && c.moveToFirst()) {
                            int ix = c.getColumnIndex(android.provider.OpenableColumns.DISPLAY_NAME);
                            if (ix >= 0) name = c.getString(ix).replaceAll("[\\\\/:*?\"<>|]", "_");
                        }
                    }
                    File out = new File(dir, name);
                    try (InputStream in = getContentResolver().openInputStream(u); OutputStream os = new FileOutputStream(out)) {
                        byte[] buf = new byte[1 << 16];
                        int r;
                        while ((r = in.read(buf)) > 0) os.write(buf, 0, r);
                    }
                    out.setLastModified(System.currentTimeMillis() - 120000);
                    n++;
                } catch (Exception e) {
                    // skip unreadable file
                }
            }
            call("rescan");
        }).start();
    }

    private void sync() {
        IpodUsb u = ipod;
        if (u == null) return;
        String g = getSharedPreferences("pb", 0).getString("guid", "");
        lastBusy = "x";
        new Thread(() -> call("sync", u, g)).start();
    }

    // ------------------------------------------------------------------ USB
    private void connect() {
        UsbDevice d = IpodUsb.find(usbMgr, getSharedPreferences("pb", 0).getBoolean("any", false));
        if (d == null) {
            ipodText.setText("No iPod found. Plug it in with the USB-C cable (long-press this button for test options).");
            return;
        }
        connecting = true;
        enable();
        if (usbMgr.hasPermission(d)) {
            openIpod(d);
        } else {
            ipodText.setText("Asking for USB permission…");
            Intent i = new Intent(ACTION_PERMISSION).setPackage(getPackageName());
            usbMgr.requestPermission(d, PendingIntent.getBroadcast(this, 0, i,
                    Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0));
        }
    }

    private void openIpod(UsbDevice d) {
        connecting = true;
        ipodText.setText("Opening " + d.getProductName() + "…");
        new Thread(() -> {
            try {
                IpodUsb u = IpodUsb.open(usbMgr, d);
                String info = "";
                PyObject r = call("ipod_info", u);
                if (r != null) {
                    JSONObject o = new JSONObject(r.toString());
                    info = o.getString("name") + (o.getBoolean("is_ipod") ? "" : "  (no iPod database found)")
                            + "\n" + (o.getLong("free") >> 20) + " MB free of " + (o.getLong("total") >> 20) + " MB";
                }
                ipod = u;
                final String shown = info;
                ui.post(() -> {
                    connecting = false;
                    ipodText.setText("Connected: " + shown);
                    btnConnect.setText("Reconnect");
                    enable();
                });
            } catch (Throwable t) {
                ui.post(() -> {
                    connecting = false;
                    ipodText.setText("Couldn't open the iPod: " + t.getMessage());
                    enable();
                });
            }
        }).start();
    }

    private void disconnect(String why) {
        IpodUsb u = ipod;
        ipod = null;
        if (u != null) new Thread(u::close).start();
        connecting = false;
        ipodText.setText(why);
        btnConnect.setText("Connect iPod");
        enable();
    }

    /** Test options (long-press the connect button): talk to a USB stick that holds a copy of an iPod. */
    private void guidDialog() {
        SharedPreferences sp = getSharedPreferences("pb", 0);
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(dp(20), dp(8), dp(20), 0);
        final EditText g = new EditText(this);
        g.setHint("iPod ID override (16 hex digits)");
        g.setText(sp.getString("guid", ""));
        box.addView(g);
        final android.widget.CheckBox any = new android.widget.CheckBox(this);
        any.setText("Allow any USB stick (testing)");
        any.setChecked(sp.getBoolean("any", false));
        box.addView(any);
        new AlertDialog.Builder(this).setTitle("Test options").setView(box)
                .setPositiveButton("Save", (dd, w) -> sp.edit().putString("guid", g.getText().toString().trim())
                        .putBoolean("any", any.isChecked()).apply())
                .setNegativeButton("Cancel", null).show();
    }
}
