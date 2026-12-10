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
import android.hardware.usb.UsbConfiguration;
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

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.Random;

/**
 * Proof of concept for syncing an iPod from Android over USB, without root.
 *
 * "Scan" is read-only: it lists the USB interfaces, claims the mass-storage interface, runs SCSI
 * commands and walks the FAT32 file system. "Write test" exercises the FAT32 write driver, and only
 * ever on a USB disk that is NOT an Apple device: it works inside one folder it creates and removes.
 */
public class MainActivity extends Activity {
    static final String ACTION_PERMISSION = "com.podbridge.usbtest.PERMISSION";
    static final int APPLE = 0x05AC;

    private TextView out;
    private ScrollView scroll;
    private final StringBuilder report = new StringBuilder();
    private UsbManager usb;
    private volatile boolean busy = false;
    private boolean pendingWrite = false;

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
            probeAsync(d, pendingWrite);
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
        title.setText("PodBridge USB test v4");
        title.setTextSize(18);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        root.addView(title);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        Button scan = new Button(this);
        scan.setText("Scan (read-only)");
        scan.setOnClickListener(v -> scan(false));
        Button wr = new Button(this);
        wr.setText("Write test (USB stick)");
        wr.setOnClickListener(v -> scan(true));
        Button copy = new Button(this);
        copy.setText("Copy");
        copy.setOnClickListener(v -> {
            ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
            cm.setPrimaryClip(ClipData.newPlainText("report", report.toString()));
            Toast.makeText(this, "Report copied", Toast.LENGTH_SHORT).show();
        });
        row.addView(scan);
        row.addView(wr);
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

        say("Scan (read-only): reads an iPod (or any USB disk) and lists its files.");
        say("Write test: ONLY for a USB stick you don't mind about (FAT32). It never touches an Apple device.");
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

    static boolean hasMsc(UsbDevice d) {
        for (int ci = 0; ci < d.getConfigurationCount(); ci++) {
            UsbConfiguration cfg = d.getConfiguration(ci);
            for (int ii = 0; ii < cfg.getInterfaceCount(); ii++)
                if (cfg.getInterface(ii).getInterfaceClass() == UsbConstants.USB_CLASS_MASS_STORAGE) return true;
        }
        return false;
    }

    void scan(boolean write) {
        if (busy) return;
        Map<String, UsbDevice> devs = usb.getDeviceList();
        say("");
        say("USB devices seen by the phone: " + devs.size());
        UsbDevice pick = null;
        for (UsbDevice d : devs.values()) {
            say(String.format("  %s  %04X:%04X  class %d  mass-storage: %s", d.getDeviceName(), d.getVendorId(), d.getProductId(),
                    d.getDeviceClass(), hasMsc(d)));
            boolean apple = d.getVendorId() == APPLE;
            if (write) {
                if (!apple && hasMsc(d) && pick == null) pick = d;
            } else {
                if (apple) pick = d;
                else if (pick == null && hasMsc(d)) pick = d;
            }
        }
        if (pick == null) {
            say(write ? "No USB stick found. (The write test never touches an Apple device; plug in a stick instead.)"
                    : "No Apple or USB storage device found.");
            return;
        }
        busy = true;
        pendingWrite = write;
        if (usb.hasPermission(pick)) {
            probeAsync(pick, write);
        } else {
            say("Asking for permission to use it...");
            Intent i = new Intent(ACTION_PERMISSION).setPackage(getPackageName());
            int flags = Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0;
            usb.requestPermission(pick, PendingIntent.getBroadcast(this, 0, i, flags));
        }
    }

    void probeAsync(UsbDevice d, boolean write) {
        busy = true;
        new Thread(() -> {
            try {
                probe(d, write);
            } catch (Throwable t) {
                say("FAILED: " + t);
                for (StackTraceElement e : t.getStackTrace()) {
                    say("    at " + e);
                    if (e.getClassName().startsWith("android.") || e.getLineNumber() < 0) break;
                }
            } finally {
                if (conn != null) {
                    try {
                        conn.close();
                    } catch (Throwable ignored) {
                    }
                    conn = null;
                }
                busy = false;
                say("--- done ---");
            }
        }, "probe").start();
    }

    // ------------------------------------------------------------------ USB

    private UsbDeviceConnection conn;
    private UsbEndpoint epIn, epOut;
    private int ifaceId, tag = 1;
    int bs = 512;

    void probe(UsbDevice d, boolean write) throws Exception {
        if (write && d.getVendorId() == APPLE) throw new Exception("refusing to run the write test on an Apple device");
        say("");
        say("== Device ==");
        say(String.format("%04X:%04X  %s / %s", d.getVendorId(), d.getProductId(), d.getManufacturerName(), d.getProductName()));
        say("serial: " + d.getSerialNumber() + "   configurations: " + d.getConfigurationCount());

        UsbInterface msc = null;
        int mscConfigIndex = -1;
        for (int ci = 0; ci < d.getConfigurationCount(); ci++) {
            UsbConfiguration cfg = d.getConfiguration(ci);
            say(String.format("  config #%d (id %d): %d interface(s), max power %d mA", ci, cfg.getId(), cfg.getInterfaceCount(), cfg.getMaxPower()));
            for (int ii = 0; ii < cfg.getInterfaceCount(); ii++) {
                UsbInterface in = cfg.getInterface(ii);
                say(String.format("    interface %d alt %d: class %d sub %d proto %d, %d endpoint(s)",
                        in.getId(), in.getAlternateSetting(), in.getInterfaceClass(), in.getInterfaceSubclass(),
                        in.getInterfaceProtocol(), in.getEndpointCount()));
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
        say(String.format("== Mass storage: config #%d, interface %d ==", mscConfigIndex, msc.getId()));
        say("claiming the interface...");
        boolean claimed = conn.claimInterface(msc, true);
        say("claimInterface (force): " + claimed);
        if (!claimed && mscConfigIndex >= 0) {
            say("setConfiguration: " + conn.setConfiguration(d.getConfiguration(mscConfigIndex)));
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
        say("BOT reset: " + conn.controlTransfer(0x21, 0xFF, 0, ifaceId, null, 0, 3000));
        byte[] lun = new byte[1];
        int r = conn.controlTransfer(0xA1, 0xFE, 0, ifaceId, lun, 1, 3000);
        say("max LUN: " + (r == 1 ? lun[0] : "(not answered: " + r + ")"));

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
        say("INQUIRY: vendor '" + Fat32.ascii(inq, 8, 8).trim() + "' product '" + Fat32.ascii(inq, 16, 16).trim() + "'");
        byte[] cap = scsi(new byte[]{0x25, 0, 0, 0, 0, 0, 0, 0, 0, 0}, 8);
        long lastLba = be32(cap, 0);
        bs = (int) be32(cap, 4);
        say("READ CAPACITY: " + (lastLba + 1) + " blocks x " + bs + " bytes = " + ((lastLba + 1) * bs / (1024 * 1024)) + " MB");

        say("");
        say("== File system ==");
        UsbDisk disk = new UsbDisk();
        Fat32 fat = new Fat32(new DevIO(disk), this::say);
        fat.mount();
        if (write) {
            writeTest(fat, disk);
        } else {
            readOnlyTour(fat);
        }
    }

    void readOnlyTour(Fat32 fat) throws Exception {
        List<Fat32.Ent> rootList = fat.list(fat.rootCluster);
        say("root: " + names(rootList));
        Fat32.Ent ctl = Fat32.find(rootList, "iPod_Control");
        if (ctl == null) {
            say("RESULT: disk read works (no iPod_Control folder here, so this isn't an iPod).");
            return;
        }
        List<Fat32.Ent> ctlList = fat.list(ctl.cluster);
        say("iPod_Control: " + names(ctlList));
        Fat32.Ent itunes = Fat32.find(ctlList, "iTunes");
        if (itunes != null) {
            List<Fat32.Ent> it = fat.list(itunes.cluster);
            StringBuilder sb = new StringBuilder();
            for (Fat32.Ent e : it) sb.append(e.name).append(e.dir ? "/" : " (" + e.size + " B)").append("  ");
            say("iPod_Control/iTunes: " + sb);
            Fat32.Ent db = Fat32.find(it, "iTunesCDB");
            if (db == null) db = Fat32.find(it, "iTunesDB");
            if (db != null) say("database " + db.name + " starts with '" + Fat32.ascii(fat.readFile(db, 16), 0, 4) + "' (expect mhbd)");
        }
        StringBuilder st = new StringBuilder();
        List<String> bad = fat.verify(st);
        say("consistency check (read-only): " + st + (bad.isEmpty() ? "  OK" : "  PROBLEMS: " + bad));
        say("");
        say("RESULT: SUCCESS. The phone can read this disk's file system over USB without root.");
    }

    /** Never runs on an Apple device (checked in probe). Works only inside the PODBRIDGE_TEST folder. */
    void writeTest(Fat32 fat, UsbDisk disk) throws Exception {
        say("== Write test (only touches the folder PODBRIDGE_TEST) ==");
        StringBuilder st = new StringBuilder();
        List<String> bad = fat.verify(st);
        say("consistency before: " + st + (bad.isEmpty() ? "  OK" : "  PROBLEMS: " + bad));
        if (!bad.isEmpty()) {
            say("RESULT: the disk already has file-system problems, so I'm not writing to it.");
            return;
        }
        Fat32.Ent old = Fat32.find(fat.list(fat.rootCluster), "PODBRIDGE_TEST");
        if (old != null) {
            say("an old PODBRIDGE_TEST folder exists; removing it first");
            fat.delete(old);
        }
        Fat32.Ent dir = fat.mkdir(fat.rootCluster, "PODBRIDGE_TEST");
        Random rnd = new Random(7);
        int[] sizes = {0, 1, 4095, 4096, 65537, 1 << 20, 8 << 20};
        String[] names = {"Zero.bin", "One byte.bin", "Almost 4K.bin", "Exactly 4K.bin", "Odd size 65537.bin",
                "One megabyte with a long name.mp3", "Café – 日本語 8MB.m4v"};
        String[] sums = new String[sizes.length];
        long t0 = System.currentTimeMillis();
        long bytes = 0;
        for (int i = 0; i < sizes.length; i++) {
            byte[] data = new byte[sizes[i]];
            rnd.nextBytes(data);
            sums[i] = md5(data);
            fat.putFile(dir.cluster, names[i], data);
            bytes += data.length;
        }
        long ms = System.currentTimeMillis() - t0;
        say(String.format("wrote %d files, %.1f MB in %.1f s (%.1f MB/s)", sizes.length, bytes / 1048576.0, ms / 1000.0,
                bytes / 1048576.0 / Math.max(ms / 1000.0, 0.001)));

        // read everything back through a brand-new driver instance, so nothing comes from the cache
        DevIO io2 = new DevIO(disk);
        Fat32 f2 = new Fat32(io2, s -> { });
        f2.mount();
        Fat32.Ent d2 = Fat32.find(f2.list(f2.rootCluster), "PODBRIDGE_TEST");
        if (d2 == null) throw new Exception("PODBRIDGE_TEST folder is not there after remount");
        int wrong = 0;
        t0 = System.currentTimeMillis();
        long rb = 0;
        for (int i = 0; i < sizes.length; i++) {
            Fat32.Ent e = Fat32.find(f2.list(d2.cluster), names[i]);
            if (e == null) {
                say("  MISSING after remount: " + names[i]);
                wrong++;
                continue;
            }
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            f2.copyOut(e, bo);
            rb += bo.size();
            if (e.size != sizes[i] || !md5(bo.toByteArray()).equals(sums[i])) {
                say("  WRONG CONTENT: " + names[i]);
                wrong++;
            }
        }
        ms = System.currentTimeMillis() - t0;
        say(String.format("read back %d files through a fresh driver: %d wrong (%.1f MB/s)", sizes.length, wrong,
                rb / 1048576.0 / Math.max(ms / 1000.0, 0.001)));

        Fat32.Ent e0 = Fat32.find(f2.list(d2.cluster), "Zero.bin");
        f2.rename(e0, d2.cluster, "Renamed zero-length file.bin");
        List<String> mid = f2.verify(new StringBuilder());
        say("consistency with files present: " + (mid.isEmpty() ? "OK" : "PROBLEMS: " + mid));

        for (Fat32.Ent e : f2.list(d2.cluster)) f2.delete(e);
        f2.delete(d2);
        StringBuilder st2 = new StringBuilder();
        List<String> after = f2.verify(st2);
        say("consistency after cleanup: " + st2 + (after.isEmpty() ? "  OK" : "  PROBLEMS: " + after));
        boolean gone = Fat32.find(f2.list(f2.rootCluster), "PODBRIDGE_TEST") == null;
        say("test folder removed: " + gone);
        say("");
        if (wrong == 0 && mid.isEmpty() && after.isEmpty() && gone)
            say("RESULT: SUCCESS. The phone can write to this disk over USB: files, folders, long names, rename, delete.");
        else
            say("RESULT: PROBLEMS FOUND, see above. Don't use this stick for anything important until it has been checked on a PC.");
    }

    static String md5(byte[] b) throws Exception {
        StringBuilder sb = new StringBuilder();
        for (byte x : MessageDigest.getInstance("MD5").digest(b)) sb.append(String.format("%02x", x));
        return sb.toString();
    }

    static String names(List<Fat32.Ent> l) {
        StringBuilder sb = new StringBuilder();
        for (Fat32.Ent e : l) sb.append(e.name).append(e.dir ? "/" : "").append("  ");
        return sb.toString();
    }

    // ------------------------------------------------------------------ SCSI over bulk-only transport

    /** The USB disk as a RawDisk for the FAT32 driver. */
    class UsbDisk implements RawDisk {
        public int blockSize() {
            return bs;
        }

        public int maxBlocksPerCommand() {
            return Math.max(1, 65536 / bs);
        }

        public byte[] readBlocks(long lba, int count) throws Exception {
            byte[] out = new byte[count * bs];
            int done = 0;
            int per = maxBlocksPerCommand();
            while (done < count) {
                int c = Math.min(count - done, per);
                long l = lba + done;
                byte[] cdb = {0x28, 0, (byte) (l >> 24), (byte) (l >> 16), (byte) (l >> 8), (byte) l, 0, (byte) (c >> 8), (byte) c, 0};
                byte[] part = scsi(cdb, c * bs);
                System.arraycopy(part, 0, out, done * bs, part.length);
                done += c;
            }
            return out;
        }

        public void writeBlocks(long lba, byte[] data, int count) throws Exception {
            int done = 0;
            int per = maxBlocksPerCommand();
            while (done < count) {
                int c = Math.min(count - done, per);
                long l = lba + done;
                byte[] cdb = {0x2A, 0, (byte) (l >> 24), (byte) (l >> 16), (byte) (l >> 8), (byte) l, 0, (byte) (c >> 8), (byte) c, 0};
                scsiOut(cdb, data, done * bs, c * bs);
                done += c;
            }
        }
    }

    private byte[] cbw(byte[] cdb, int len, boolean in, int myTag) {
        byte[] cbw = new byte[31];
        le32(cbw, 0, 0x43425355);
        le32(cbw, 4, myTag);
        le32(cbw, 8, len);
        cbw[12] = (byte) (in && len > 0 ? 0x80 : 0);
        cbw[14] = (byte) cdb.length;
        System.arraycopy(cdb, 0, cbw, 15, cdb.length);
        return cbw;
    }

    private void readCsw(int myTag, byte[] cdb) throws Exception {
        byte[] csw = new byte[13];
        int n = conn.bulkTransfer(epIn, csw, 13, 10000);
        if (n != 13) {
            clearHalt(epIn);
            n = conn.bulkTransfer(epIn, csw, 13, 10000);
        }
        if (n != 13) throw new Exception("no CSW (" + n + ")");
        if (le32(csw, 0) != 0x53425355 || le32(csw, 4) != myTag) throw new Exception("bad CSW");
        if (csw[12] != 0) throw new Exception("SCSI command 0x" + Integer.toHexString(cdb[0] & 0xFF) + " failed, status " + csw[12]);
    }

    /** Data-in (or no data) SCSI command. */
    byte[] scsi(byte[] cdb, int len) throws Exception {
        int myTag = tag++;
        byte[] cbw = cbw(cdb, len, true, myTag);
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
            if (n < epIn.getMaxPacketSize() && got < len) break;
        }
        readCsw(myTag, cdb);
        if (got < len) throw new Exception("short data " + got + "/" + len);
        return data;
    }

    /** Data-out SCSI command (WRITE). */
    void scsiOut(byte[] cdb, byte[] data, int off, int len) throws Exception {
        int myTag = tag++;
        byte[] cbw = cbw(cdb, len, false, myTag);
        int r = conn.bulkTransfer(epOut, cbw, cbw.length, 5000);
        if (r != cbw.length) throw new Exception("CBW send failed (" + r + ")");
        int sent = 0;
        while (sent < len) {
            int n = conn.bulkTransfer(epOut, data, off + sent, Math.min(len - sent, 16384), 10000);
            if (n <= 0) {
                clearHalt(epOut);
                throw new Exception("write stalled after " + sent + "/" + len + " bytes (" + n + ")");
            }
            sent += n;
        }
        readCsw(myTag, cdb);
    }

    void clearHalt(UsbEndpoint e) {
        conn.controlTransfer(0x02, 0x01, 0, e.getAddress(), null, 0, 3000);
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
}
