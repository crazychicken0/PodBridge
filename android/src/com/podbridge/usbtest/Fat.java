package com.podbridge.usbtest;

import java.io.ByteArrayOutputStream;
import java.util.ArrayList;
import java.util.List;

/** Minimal read-only FAT32 reader on top of MainActivity's SCSI block reads. */
class Fat {
    static class Entry {
        String name;
        boolean dir;
        long cluster, size;
    }

    private final MainActivity disk;
    private long part;          // first sector of the FAT32 volume
    private int bps, spc;
    private long fatStart, dataStart;
    long rootCluster;

    Fat(MainActivity d) {
        disk = d;
    }

    void mount() throws Exception {
        byte[] s0 = disk.readBlocks(0, 1);
        if ((s0[510] & 0xFF) != 0x55 || (s0[511] & 0xFF) != 0xAA) throw new Exception("sector 0 has no 55AA signature");
        part = 0;
        boolean isBoot = (s0[0] & 0xFF) == 0xEB || (s0[0] & 0xFF) == 0xE9;
        if (!isBoot) {                                   // MBR: use the first partition
            part = MainActivity.le32(s0, 0x1BE + 8) & 0xFFFFFFFFL;
            disk.say(String.format("MBR: partition 1 type 0x%02X starts at sector %d", s0[0x1BE + 4] & 0xFF, part));
        }
        byte[] b = disk.readBlocks(part, 1);
        bps = (b[11] & 0xFF) | ((b[12] & 0xFF) << 8);
        spc = b[13] & 0xFF;
        int resv = (b[14] & 0xFF) | ((b[15] & 0xFF) << 8);
        int nfats = b[16] & 0xFF;
        long fatSz = MainActivity.le32(b, 36) & 0xFFFFFFFFL;
        rootCluster = MainActivity.le32(b, 44) & 0xFFFFFFFFL;
        if (bps == 0 || spc == 0 || fatSz == 0) throw new Exception("not a FAT32 boot sector");
        fatStart = part + resv;
        dataStart = fatStart + nfats * fatSz;
        disk.say("FAT32: " + bps + " bytes/sector, " + spc + " sectors/cluster, root cluster " + rootCluster
                + ", label '" + MainActivity.ascii(b, 71, 11).trim() + "'");
    }

    private long lastFatSector = -1;
    private byte[] fatCache;

    private long next(long cluster) throws Exception {
        long off = cluster * 4;
        long sec = fatStart + off / bps;
        if (sec != lastFatSector) {
            fatCache = disk.readBlocks(sec, 1);
            lastFatSector = sec;
        }
        return (MainActivity.le32(fatCache, (int) (off % bps)) & 0x0FFFFFFFL);
    }

    byte[] readChain(long cluster, long limit) throws Exception {
        ByteArrayOutputStream o = new ByteArrayOutputStream();
        int guard = 0;
        while (cluster >= 2 && cluster < 0x0FFFFFF8L && o.size() < limit && guard++ < 100000) {
            byte[] c = disk.readBlocks(dataStart + (cluster - 2) * spc, spc);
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
