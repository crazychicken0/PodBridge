package com.podbridge.app.usb;

import android.hardware.usb.UsbConfiguration;
import android.hardware.usb.UsbConstants;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbDeviceConnection;
import android.hardware.usb.UsbEndpoint;
import android.hardware.usb.UsbInterface;
import android.hardware.usb.UsbManager;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.List;

/**
 * An iPod (or any USB mass-storage disk) seen as a folder tree. Everything the Python sync engine
 * needs, with simple types so Chaquopy can call it: paths are iPod-relative ("iPod_Control/Music/F00/AB.mp3").
 */
public class IpodUsb {
    public static final int APPLE = 0x05AC;

    private final UsbDeviceConnection conn;
    private UsbEndpoint epIn, epOut;
    private int ifaceId, tag = 1, bs = 512;
    private Fat32 fat;
    public final String serial, name;
    public String log = "";

    public static boolean hasMsc(UsbDevice d) {
        for (int ci = 0; ci < d.getConfigurationCount(); ci++) {
            UsbConfiguration cfg = d.getConfiguration(ci);
            for (int ii = 0; ii < cfg.getInterfaceCount(); ii++)
                if (cfg.getInterface(ii).getInterfaceClass() == UsbConstants.USB_CLASS_MASS_STORAGE) return true;
        }
        return false;
    }

    /** The first Apple mass-storage device (or, if allowAny, any mass-storage device). */
    public static UsbDevice find(UsbManager usb, boolean allowAny) {
        UsbDevice other = null;
        for (UsbDevice d : usb.getDeviceList().values()) {
            if (!hasMsc(d)) continue;
            if (d.getVendorId() == APPLE) return d;
            if (other == null) other = d;
        }
        return allowAny ? other : null;
    }

    public static IpodUsb open(UsbManager usb, UsbDevice d) throws Exception {
        return new IpodUsb(usb, d);
    }

    private IpodUsb(UsbManager usb, UsbDevice d) throws Exception {
        UsbInterface msc = null;
        int cfgIndex = -1;
        for (int ci = 0; ci < d.getConfigurationCount() && msc == null; ci++) {
            UsbConfiguration cfg = d.getConfiguration(ci);
            for (int ii = 0; ii < cfg.getInterfaceCount(); ii++) {
                UsbInterface in = cfg.getInterface(ii);
                if (in.getInterfaceClass() == UsbConstants.USB_CLASS_MASS_STORAGE) {
                    msc = in;
                    cfgIndex = ci;
                    break;
                }
            }
        }
        if (msc == null) throw new Exception("this USB device has no storage interface");
        serial = d.getSerialNumber() == null ? "" : d.getSerialNumber();
        name = d.getProductName() == null ? "USB disk" : d.getProductName();
        conn = usb.openDevice(d);
        if (conn == null) throw new Exception("couldn't open the USB device (permission?)");
        boolean ok = conn.claimInterface(msc, true);
        if (!ok) {
            conn.setConfiguration(d.getConfiguration(cfgIndex));
            ok = conn.claimInterface(msc, true);
        }
        if (!ok) throw new Exception("couldn't claim the storage interface (replug the iPod and try again)");
        ifaceId = msc.getId();
        for (int i = 0; i < msc.getEndpointCount(); i++) {
            UsbEndpoint e = msc.getEndpoint(i);
            if (e.getType() != UsbConstants.USB_ENDPOINT_XFER_BULK) continue;
            if (e.getDirection() == UsbConstants.USB_DIR_IN) epIn = e; else epOut = e;
        }
        if (epIn == null || epOut == null) throw new Exception("no bulk endpoints");
        conn.controlTransfer(0x21, 0xFF, 0, ifaceId, null, 0, 3000);          // bulk-only reset
        boolean ready = false;
        for (int i = 0; i < 6 && !ready; i++) {
            try {
                scsi(new byte[]{0x00, 0, 0, 0, 0, 0}, 0);
                ready = true;
            } catch (Exception e) {
                Thread.sleep(500);
            }
        }
        if (!ready) throw new Exception("the disk didn't become ready");
        byte[] cap = scsi(new byte[]{0x25, 0, 0, 0, 0, 0, 0, 0, 0, 0}, 8);
        bs = (int) be32(cap, 4);
        fat = new Fat32(new DevIO(new Disk()), s -> log += s + "\n");
        fat.mount();
    }

    public boolean isApple(UsbDevice d) {
        return d.getVendorId() == APPLE;
    }

    // ------------------------------------------------------------------ file API

    /** "name\tD or F\tsize" per entry; empty if the folder doesn't exist. */
    public synchronized String[] listdir(String path) throws Exception {
        Fat32.Ent e = fat.resolve(path);
        if (e == null || !e.dir) return new String[0];
        List<String> out = new ArrayList<>();
        for (Fat32.Ent c : fat.list(e.cluster)) {
            if (c.name.equals(".") || c.name.equals("..")) continue;
            out.add(c.name + "\t" + (c.dir ? "D" : "F") + "\t" + c.size);
        }
        return out.toArray(new String[0]);
    }

    public synchronized boolean exists(String path) throws Exception {
        return fat.resolve(path) != null;
    }

    public synchronized void readTo(String path, String localPath) throws Exception {
        Fat32.Ent e = fat.resolve(path);
        if (e == null || e.dir) throw new Exception("not on the iPod: " + path);
        File f = new File(localPath);
        if (f.getParentFile() != null) f.getParentFile().mkdirs();
        try (OutputStream os = new FileOutputStream(f)) {
            fat.copyOut(e, os);
        }
    }

    public synchronized void writeFrom(String localPath, String path) throws Exception {
        int i = path.lastIndexOf('/');
        String dir = i < 0 ? "" : path.substring(0, i), name = path.substring(i + 1);
        Fat32.Ent d = fat.mkdirs(dir);
        File f = new File(localPath);
        try (InputStream in = new FileInputStream(f)) {
            fat.putFile(d.cluster, name, in, f.length());
        }
    }

    public synchronized void delete(String path) throws Exception {
        Fat32.Ent e = fat.resolve(path);
        if (e != null) fat.delete(e);
    }

    public synchronized void mkdirs(String path) throws Exception {
        fat.mkdirs(path);
    }

    public synchronized long total() {
        return fat.countClusters * fat.clusterB;
    }

    public synchronized long free() throws Exception {
        long n = 0;
        for (long c = 2; c < fat.countClusters + 2; c++) if (fat.fatGet(c) == 0) n++;
        return n * fat.clusterB;
    }

    public synchronized void flush() throws Exception {
        fat.io.flush();
    }

    /** Empty string if the file system is consistent, else the problems. */
    public synchronized String verify() throws Exception {
        StringBuilder st = new StringBuilder();
        List<String> bad = fat.verify(st);
        return bad.isEmpty() ? "" : String.join("; ", bad);
    }

    public void close() {
        try {
            fat.io.flush();
        } catch (Throwable ignored) {
        }
        try {
            conn.releaseInterface(null);
        } catch (Throwable ignored) {
        }
        conn.close();
    }

    // ------------------------------------------------------------------ SCSI over bulk-only transport

    class Disk implements RawDisk {
        public int blockSize() {
            return bs;
        }

        public int maxBlocksPerCommand() {
            return Math.max(1, 65536 / bs);
        }

        public byte[] readBlocks(long lba, int count) throws Exception {
            byte[] out = new byte[count * bs];
            int done = 0, per = maxBlocksPerCommand();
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
            int done = 0, per = maxBlocksPerCommand();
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

    private byte[] scsi(byte[] cdb, int len) throws Exception {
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

    private void scsiOut(byte[] cdb, byte[] data, int off, int len) throws Exception {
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

    private void clearHalt(UsbEndpoint e) {
        conn.controlTransfer(0x02, 0x01, 0, e.getAddress(), null, 0, 3000);
    }

    private static long be32(byte[] b, int o) {
        return ((b[o] & 0xFFL) << 24) | ((b[o + 1] & 0xFFL) << 16) | ((b[o + 2] & 0xFFL) << 8) | (b[o + 3] & 0xFFL);
    }

    private static void le32(byte[] b, int o, int v) {
        b[o] = (byte) v;
        b[o + 1] = (byte) (v >> 8);
        b[o + 2] = (byte) (v >> 16);
        b[o + 3] = (byte) (v >> 24);
    }

    private static int le32(byte[] b, int o) {
        return (b[o] & 0xFF) | ((b[o + 1] & 0xFF) << 8) | ((b[o + 2] & 0xFF) << 16) | ((b[o + 3] & 0xFF) << 24);
    }
}
