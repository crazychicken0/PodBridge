package com.podbridge.usbtest;

import java.io.ByteArrayOutputStream;
import java.util.ArrayList;
import java.util.List;

/**
 * Minimal read-only FAT32 reader on top of MainActivity's SCSI block reads.
 * Everything is addressed in bytes, because the iPod's disk has 4096-byte blocks
 * (and the FAT32 volume's own sector size may differ from the device's block size).
 */
class Fat {
    static class Entry {
        String name;
        boolean dir;
        long cluster, size;
    }

    private final MainActivity disk;
    private long volOff;                 // byte offset of the FAT32 volume on the device
    private int bps, spc;
    private long fatStartB, dataStartB, clusterB;
    long rootCluster;

    Fat(MainActivity d) {
        disk = d;
    }

    private static boolean looksLikeFat32(byte[] b) {
        if (b.length < 512) return false;
        int bps = (b[11] & 0xFF) | ((b[12] & 0xFF) << 8);
        int spc = b[13] & 0xFF;
        int nfats = b[16] & 0xFF;
        long fatSz = MainActivity.le32(b, 36) & 0xFFFFFFFFL;
        boolean pow2 = bps >= 512 && bps <= 4096 && (bps & (bps - 1)) == 0;
        boolean spcOk = spc > 0 && (spc & (spc - 1)) == 0;
        return pow2 && spcOk && (nfats == 1 || nfats == 2) && fatSz > 0;
    }

    private static String hex(byte[] b, int o, int n) {
        StringBuilder sb = new StringBuilder();
        for (int i = o; i < o + n && i < b.length; i++) sb.append(String.format("%02X ", b[i] & 0xFF));
        return sb.toString();
    }

    void mount() throws Exception {
        byte[] s0 = disk.readBytes(0, 4096);
        disk.say("sector 0 starts: " + hex(s0, 0, 16));
        disk.say("signature at 510: " + hex(s0, 510, 2) + " (expect 55 AA)");
        volOff = -1;
        if (looksLikeFat32(s0)) {
            volOff = 0;
            disk.say("sector 0 is itself a FAT32 boot sector (no partition table)");
        } else {
            for (int i = 0; i < 4 && volOff < 0; i++) {
                int e = 0x1BE + 16 * i;
                int type = s0[e + 4] & 0xFF;
                long lba = MainActivity.le32(s0, e + 8) & 0xFFFFFFFFL;
                long len = MainActivity.le32(s0, e + 12) & 0xFFFFFFFFL;
                disk.say(String.format("partition %d: type 0x%02X start LBA %d length %d  (%s)", i + 1, type, lba, len, hex(s0, e, 16)));
                if (type == 0 || lba == 0) continue;
                long[] units = {disk.bs, 512};          // the table may count 4096-byte or 512-byte sectors
                for (long u : units) {
                    byte[] b = disk.readBytes(lba * u, 4096);
                    if (looksLikeFat32(b)) {
                        volOff = lba * u;
                        disk.say("  FAT32 boot sector found at byte offset " + volOff + " (LBA counted in " + u + "-byte units)");
                        break;
                    }
                }
            }
        }
        if (volOff < 0) throw new Exception("no FAT32 volume found (see the sector dump above)");

        byte[] b = disk.readBytes(volOff, 4096);
        bps = (b[11] & 0xFF) | ((b[12] & 0xFF) << 8);
        spc = b[13] & 0xFF;
        int resv = (b[14] & 0xFF) | ((b[15] & 0xFF) << 8);
        int nfats = b[16] & 0xFF;
        long fatSz = MainActivity.le32(b, 36) & 0xFFFFFFFFL;
        rootCluster = MainActivity.le32(b, 44) & 0xFFFFFFFFL;
        fatStartB = volOff + (long) resv * bps;
        dataStartB = fatStartB + (long) nfats * fatSz * bps;
        clusterB = (long) spc * bps;
        disk.say("FAT32: " + bps + " bytes/sector, " + spc + " sectors/cluster (" + clusterB + " B), root cluster "
                + rootCluster + ", label '" + MainActivity.ascii(b, 71, 11).trim() + "'");
    }

    private long next(long cluster) throws Exception {
        byte[] e = disk.readBytes(fatStartB + cluster * 4, 4);
        return MainActivity.le32(e, 0) & 0x0FFFFFFFL;
    }

    byte[] readChain(long cluster, long limit) throws Exception {
        ByteArrayOutputStream o = new ByteArrayOutputStream();
        int guard = 0;
        while (cluster >= 2 && cluster < 0x0FFFFFF8L && o.size() < limit && guard++ < 100000) {
            byte[] c = disk.readBytes(dataStartB + (cluster - 2) * clusterB, (int) clusterB);
            o.write(c, 0, c.length);
            cluster = next(cluster);
        }
        byte[] all = o.toByteArray();
        if (all.length > limit) {
            byte[] cut = new byte[(int) limit];
            System.arraycopy(all, 0, cut, 0, (int) limit);
            return cut;
        }
        return all;
    }

    byte[] readFile(Entry e, int max) throws Exception {
        byte[] d = readChain(e.cluster, Math.min(max, e.size));
        if (d.length > e.size) {
            byte[] cut = new byte[(int) e.size];
            System.arraycopy(d, 0, cut, 0, cut.length);
            return cut;
        }
        return d;
    }

    List<Entry> list(long cluster) throws Exception {
        byte[] d = readChain(cluster, 2 * 1024 * 1024);
        List<Entry> out = new ArrayList<>();
        StringBuilder lfn = new StringBuilder();
        for (int o = 0; o + 32 <= d.length; o += 32) {
            int first = d[o] & 0xFF;
            if (first == 0) break;
            if (first == 0xE5) {
                lfn.setLength(0);
                continue;
            }
            int attr = d[o + 11] & 0xFF;
            if (attr == 0x0F) {                          // long-file-name piece (stored last piece first)
                StringBuilder piece = new StringBuilder();
                int[][] spans = {{1, 5}, {14, 6}, {28, 2}};
                for (int[] sp : spans)
                    for (int i = 0; i < sp[1]; i++) {
                        int ch = (d[o + sp[0] + 2 * i] & 0xFF) | ((d[o + sp[0] + 2 * i + 1] & 0xFF) << 8);
                        if (ch == 0 || ch == 0xFFFF) break;
                        piece.append((char) ch);
                    }
                lfn.insert(0, piece);
                continue;
            }
            if ((attr & 0x08) != 0) {                    // volume label
                lfn.setLength(0);
                continue;
            }
            Entry e = new Entry();
            if (lfn.length() > 0) {
                e.name = lfn.toString();
            } else {
                String base = MainActivity.ascii(d, o, 8).trim(), ext = MainActivity.ascii(d, o + 8, 3).trim();
                e.name = ext.isEmpty() ? base : base + "." + ext;
            }
            lfn.setLength(0);
            if (e.name.equals(".") || e.name.equals("..")) continue;
            e.dir = (attr & 0x10) != 0;
            e.cluster = ((d[o + 20] & 0xFFL) << 16) | ((d[o + 21] & 0xFFL) << 24) | (d[o + 26] & 0xFFL) | ((d[o + 27] & 0xFFL) << 8);
            e.size = MainActivity.le32(d, o + 28) & 0xFFFFFFFFL;
            out.add(e);
        }
        return out;
    }

    static Entry find(List<Entry> l, String name) {
        for (Entry e : l) if (e.name.equalsIgnoreCase(name)) return e;
        return null;
    }
}
