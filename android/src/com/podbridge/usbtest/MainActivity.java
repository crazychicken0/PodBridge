package com.podbridge.usbtest;

import android.app.Activity;
import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.graphics.Typeface;
import android.hardware.usb.UsbConstants;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbDeviceConnection;
import android.hardware.usb.UsbEndpoint;
import android.hardware.usb.UsbInterface;
import android.hardware.usb.UsbManager;
import android.os.Build;
import android.os.Bundle;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Proof of concept: can an Android phone talk to an iPod over USB without root?
 *
 * Read-only. It lists the iPod's USB configurations and interfaces, claims the mass-storage
 * interface, sends a few SCSI commands (INQUIRY, READ CAPACITY, READ) and walks the FAT32 file
 * system down to iPod_Control. Nothing is ever written to the iPod.
 */
public class MainActivity extends Activity {
    static final String ACTION_PERMISSION = "com.podbridge.usbtest.PERMISSION";
    static final int APPLE = 0x05AC;

    private TextView out;
    private ScrollView scroll;
    private final StringBuilder report = new StringBuilder();
    private UsbManager usb;
    private volatile boolean busy = false;

    private final BroadcastReceiver receiver = new BroadcastReceiver() {
        @Override
        @SuppressWarnings("deprecation")
        public void onReceive(Context c, Intent i) {
            if (!ACTION_PERMISSION.equals(i.getAction())) return;
            UsbDevice d = i.getParcelableExtra(UsbManager.EXTRA_DEVICE);
            boolean ok = i.getBooleanExtra(UsbManager.EXTRA_PERMISSION_GRANTED, false);
            if (d == null) return;
            if (!ok) {
                say("Permission to use the USB device was denied.");
                busy = false;
                return;
            }
            say("Permission granted.");
            probeAsync(d);
        }
    };

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        usb = (UsbManager) getSystemService(Context.USB_SERVICE);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(24, 24, 24, 24);

        TextView title = new TextView(this);
        title.setText("PodBridge USB test (read-only)");
        title.setTextSize(18);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        root.addView(title);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        Button scan = new Button(this);
        scan.setText("Scan iPod");
        scan.setOnClickListener(v -> scan());
        Button copy = new Button(this);
        copy.setText("Copy report");
        copy.setOnClickListener(v -> {
            ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
            cm.setPrimaryClip(ClipData.newPlainText("report", report.toString()));
            Toast.makeText(this, "Report copied", Toast.LENGTH_SHORT).show();
        });
        row.addView(scan);
        row.addView(copy);
        root.addView(row);

        scroll = new ScrollView(this);
        out = new TextView(this);
        out.setTypeface(Typeface.MONOSPACE);
        out.setTextSize(11);
        out.setTextIsSelectable(true);
        scroll.addView(out, new ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        root.addView(scroll, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));
        setContentView(root);

        IntentFilter f = new IntentFilter(ACTION_PERMISSION);
        if (Build.VERSION.SDK_INT >= 33) registerReceiver(receiver, f, Context.RECEIVER_NOT_EXPORTED);
        else registerReceiver(receiver, f);

        say("Plug the iPod in (Lightning cable + OTG adapter), then tap \"Scan iPod\".");
        say("Android " + Build.VERSION.RELEASE + " (API " + Build.VERSION.SDK_INT + "), " + Build.MANUFACTURER + " " + Build.MODEL);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        unregisterReceiver(receiver);
    }

    void say(String s) {
        report.append(s).append('\n');
        runOnUiThread(() -> {
            out.setText(report);
            scroll.post(() -> scroll.fullScroll(ScrollView.FOCUS_DOWN));
        });
    }

    void scan() {
        if (busy) return;
        Map<String, UsbDevice> devs = usb.getDeviceList();
        say("");
        say("USB devices seen by the phone: " + devs.size());
        UsbDevice pick = null;
        for (UsbDevice d : devs.values()) {
            say(String.format("  %s  %04X:%04X  class %d", d.getDeviceName(), d.getVendorId(), d.getProductId(), d.getDeviceClass()));
            if (d.getVendorId() == APPLE) pick = d;
        }
        if (pick == null) {
            say("No Apple device found.");
            return;
        }
        busy = true;
        if (usb.hasPermission(pick)) {
            probeAsync(pick);
        } else {
            say("Asking for permission to use it...");
            Intent i = new Intent(ACTION_PERMISSION).setPackage(getPackageName());
            int flags = Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0;
            usb.requestPermission(pick, PendingIntent.getBroadcast(this, 0, i, flags));
        }
    }

    void probeAsync(UsbDevice d) {
        busy = true;
        new Thread(() -> {
            try {
                probe(d);
            } catch (Throwable t) {
                say("FAILED: " + t);
                for (StackTraceElement e : t.getStackTrace()) {
                    say("    at " + e);
                    if (e.getClassName().startsWith("android.") || e.getLineNumber() < 0) break;
                }
            } finally {
                busy = false;
                say("--- done ---");
            }
        }, "probe").start();
    }

    // ------------------------------------------------------------------ USB

    private UsbDeviceConnection conn;
    private UsbEndpoint epIn, epOut;
    private int ifaceId, tag = 1;

    void probe(UsbDevice d) throws Exception {
        say("");
        say("== Device ==");
        say(String.format("%04X:%04X  %s / %s", d.getVendorId(), d.getProductId(), d.getManufacturerName(), d.getProductName()));
        say("serial: " + d.getSerialNumber() + "   USB version: " + d.getVersion());
        say("configurations: " + d.getConfigurationCount());

        UsbInterface msc = null;
        int mscConfigIndex = -1;
        for (int ci = 0; ci < d.getConfigurationCount(); ci++) {
            android.hardware.usb.UsbConfiguration cfg = d.getConfiguration(ci);
            say(String.format("  config #%d (id %d): %d interface(s), max power %d mA", ci, cfg.getId(), cfg.getInterfaceCount(), cfg.getMaxPower()));
            for (int ii = 0; ii < cfg.getInterfaceCount(); ii++) {
                UsbInterface in = cfg.getInterface(ii);
                say(String.format("    interface %d alt %d: class %d sub %d proto %d, %d endpoint(s)",
                        in.getId(), in.getAlternateSetting(), in.getInterfaceClass(), in.getInterfaceSubclass(),
                        in.getInterfaceProtocol(), in.getEndpointCount()));
                for (int ei = 0; ei < in.getEndpointCount(); ei++) {
                    UsbEndpoint e = in.getEndpoint(ei);
                    say(String.format("      endpoint 0x%02X type %d %s max %d", e.getAddress(), e.getType(),
                            e.getDirection() == UsbConstants.USB_DIR_IN ? "IN" : "OUT", e.getMaxPacketSize()));
                }
                if (msc == null && in.getInterfaceClass() == UsbConstants.USB_CLASS_MASS_STORAGE) {
                    msc = in;
                    mscConfigIndex = ci;
                }
            }
        }
        if (msc == null) {
            say("RESULT: no mass-storage interface in any configuration.");
            return;
        }

        say("opening the device...");
        conn = usb.openDevice(d);
        if (conn == null) throw new Exception("openDevice returned null");
        say("opened.");
        say("");
        say(String.format("== Mass storage: config #%d, interface %d (sub %d proto 0x%02X) ==", mscConfigIndex, msc.getId(),
                msc.getInterfaceSubclass(), msc.getInterfaceProtocol()));
        say("claiming the interface...");
        boolean claimed = conn.claimInterface(msc, true);
        say("claimInterface (force, detaches any kernel driver): " + claimed);
        if (!claimed && mscConfigIndex >= 0) {
            boolean set = conn.setConfiguration(d.getConfiguration(mscConfigIndex));
            say("setConfiguration: " + set);
            claimed = conn.claimInterface(msc, true);
            say("claimInterface again: " + claimed);
        }
        if (!claimed) {
            say("RESULT: could not claim the mass-storage interface.");
            return;
        }
        ifaceId = msc.getId();
        for (int i = 0; i < msc.getEndpointCount(); i++) {
            UsbEndpoint e = msc.getEndpoint(i);
            if (e.getType() != UsbConstants.USB_ENDPOINT_XFER_BULK) continue;
            if (e.getDirection() == UsbConstants.USB_DIR_IN) epIn = e; else epOut = e;
        }
        if (epIn == null || epOut == null) {
            say("RESULT: no bulk endpoints.");
            return;
        }

        say("resetting the mass-storage interface...");
        int r = conn.controlTransfer(0x21, 0xFF, 0, ifaceId, null, 0, 3000);   // bulk-only mass storage reset
        say("BOT reset: " + r);
        byte[] lun = new byte[1];
        r = conn.controlTransfer(0xA1, 0xFE, 0, ifaceId, lun, 1, 3000);        // get max LUN
        say("max LUN: " + (r == 1 ? lun[0] : "(not answered: " + r + ")"));

        // wait for the unit, as the disk may still be spinning up
        boolean ready = false;
        for (int i = 0; i < 6 && !ready; i++) {
            try {
                scsi(new byte[]{0x00, 0, 0, 0, 0, 0}, 0);
                ready = true;
            } catch (Exception e) {
                say("TEST UNIT READY try " + (i + 1) + ": " + e.getMessage());
                Thread.sleep(500);
            }
        }
        say("unit ready: " + ready);

        byte[] inq = scsi(new byte[]{0x12, 0, 0, 0, 36, 0}, 36);
        say("INQUIRY: vendor '" + ascii(inq, 8, 8).trim() + "' product '" + ascii(inq, 16, 16).trim() + "' rev '" + ascii(inq, 32, 4).trim() + "'");
        byte[] cap = scsi(new byte[]{0x25, 0, 0, 0, 0, 0, 0, 0, 0, 0}, 8);
        long lastLba = be32(cap, 0);
        bs = (int) be32(cap, 4);
        say("READ CAPACITY: " + (lastLba + 1) + " blocks x " + bs + " bytes = " + ((lastLba + 1) * bs / (1024 * 1024)) + " MB");

        // ---- file system
        say("");
        say("== File system ==");
        Fat fat = new Fat(this);
        fat.mount();
        List<Fat.Entry> rootList = fat.list(fat.rootCluster);
        say("root: " + names(rootList));
        Fat.Entry ctl = Fat.find(rootList, "iPod_Control");
        if (ctl == null) {
            say("RESULT: disk read works, but there is no iPod_Control folder.");
            return;
        }
        List<Fat.Entry> ctlList = fat.list(ctl.cluster);
        say("iPod_Control: " + names(ctlList));
        Fat.Entry itunes = Fat.find(ctlList, "iTunes");
        if (itunes != null) {
            List<Fat.Entry> it = fat.list(itunes.cluster);
            StringBuilder sb = new StringBuilder();
            for (Fat.Entry e : it) sb.append(e.name).append(e.dir ? "/" : " (" + e.size + " B)").append("  ");
            say("iPod_Control/iTunes: " + sb);
            Fat.Entry db = Fat.find(it, "iTunesCDB");
            if (db == null) db = Fat.find(it, "iTunesDB");
            if (db != null) {
                byte[] head = fat.readFile(db, 16);
                say("database " + db.name + " starts with '" + ascii(head, 0, 4) + "' (expect mhbd)");
            }
        }
        Fat.Entry dev = Fat.find(ctlList, "Device");
        if (dev != null) {
            Fat.Entry si = Fat.find(fat.list(dev.cluster), "SysInfo");
            if (si != null) {
                byte[] t = fat.readFile(si, 1500);
                say("Device/SysInfo (" + si.size + " B): " + new String(t, "ISO-8859-1").replace('\0', ' ').replace("\r", ""));
            }
        }
        say("");
        say("RESULT: SUCCESS. The phone can read this iPod's file system over USB without root.");
    }

    static String names(List<Fat.Entry> l) {
        StringBuilder sb = new StringBuilder();
        for (Fat.Entry e : l) sb.append(e.name).append(e.dir ? "/" : "").append("  ");
        return sb.toString();
    }

    // ------------------------------------------------------------------ SCSI over bulk-only transport

    int bs = 512;

    /** Data-in (or no data) SCSI command. */
    byte[] scsi(byte[] cdb, int len) throws Exception {
        byte[] cbw = new byte[31];
        le32(cbw, 0, 0x43425355);
        int myTag = tag++;
        le32(cbw, 4, myTag);
        le32(cbw, 8, len);
        cbw[12] = (byte) (len > 0 ? 0x80 : 0);
        cbw[14] = (byte) cdb.length;
        System.arraycopy(cdb, 0, cbw, 15, cdb.length);
        int r = conn.bulkTransfer(epOut, cbw, cbw.length, 5000);
        if (r != cbw.length) throw new Exception("CBW send failed (" + r + ")");

        byte[] data = new byte[len];
        int got = 0;
        while (got < len) {
            int n = conn.bulkTransfer(epIn, data, got, Math.min(len - got, 16384), 10000);
            if (n < 0) {
                clearHalt(epIn);
                break;
            }
            got += n;
            if (n == 0) break;
            if (n < epIn.getMaxPacketSize() && got < len) break;   // short packet ends the data stage
        }
        byte[] csw = new byte[13];
        int n = conn.bulkTransfer(epIn, csw, 13, 10000);
        if (n != 13) {
            clearHalt(epIn);
            n = conn.bulkTransfer(epIn, csw, 13, 10000);
        }
        if (n != 13) throw new Exception("no CSW (" + n + ")");
        if (le32(csw, 0) != 0x53425355 || le32(csw, 4) != myTag) throw new Exception("bad CSW");
        if (csw[12] != 0) throw new Exception("SCSI command 0x" + Integer.toHexString(cdb[0] & 0xFF) + " failed, status " + csw[12]);
        if (got < len) throw new Exception("short data " + got + "/" + len);
        return data;
    }

    void clearHalt(UsbEndpoint e) {
        conn.controlTransfer(0x02, 0x01, 0, e.getAddress(), null, 0, 3000);
    }

    byte[] readBlocks(long lba, int count) throws Exception {
        byte[] out = new byte[count * bs];
        int done = 0;
        while (done < count) {
            int c = Math.min(count - done, 32768 / bs > 0 ? 32768 / bs : 1);
            long l = lba + done;
            byte[] cdb = {0x28, 0, (byte) (l >> 24), (byte) (l >> 16), (byte) (l >> 8), (byte) l, 0, (byte) (c >> 8), (byte) c, 0};
            byte[] part = scsi(cdb, c * bs);
            System.arraycopy(part, 0, out, done * bs, part.length);
            done += c;
        }
        return out;
    }

    /** Reads any byte range, however it lines up with the device's blocks. */
    byte[] readBytes(long off, int len) throws Exception {
        long first = off / bs, last = (off + len - 1) / bs;
        byte[] blocks = readBlocks(first, (int) (last - first + 1));
        byte[] out = new byte[len];
        System.arraycopy(blocks, (int) (off - first * bs), out, 0, len);
        return out;
    }

    // ------------------------------------------------------------------ helpers

    static long be32(byte[] b, int o) {
        return ((b[o] & 0xFFL) << 24) | ((b[o + 1] & 0xFFL) << 16) | ((b[o + 2] & 0xFFL) << 8) | (b[o + 3] & 0xFFL);
    }

    static void le32(byte[] b, int o, int v) {
        b[o] = (byte) v;
        b[o + 1] = (byte) (v >> 8);
        b[o + 2] = (byte) (v >> 16);
        b[o + 3] = (byte) (v >> 24);
    }

    static int le32(byte[] b, int o) {
        return (b[o] & 0xFF) | ((b[o + 1] & 0xFF) << 8) | ((b[o + 2] & 0xFF) << 16) | ((b[o + 3] & 0xFF) << 24);
    }

    static String ascii(byte[] b, int o, int n) {
        StringBuilder sb = new StringBuilder();
        for (int i = o; i < o + n && i < b.length; i++) sb.append(b[i] >= 32 && b[i] < 127 ? (char) b[i] : '.');
        return sb.toString();
    }
}
