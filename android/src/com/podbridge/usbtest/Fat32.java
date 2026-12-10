package com.podbridge.usbtest;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.Calendar;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

/**
 * FAT32 driver with read and write support: long file names, directories, files up to 4 GB.
 * Everything is addressed in bytes through DevIO, so 512-byte and 4096-byte sector disks both work.
 *
 * Write order for a new file: data clusters, then the FAT chain, then the directory entry, and a
 * flush at the end of every operation. FSInfo is marked "unknown" on the first change so no stale
 * free-space numbers are left behind.
 */
class Fat32 {
    interface Log {
        void say(String s);
    }

    static class Ent {
        String name;
        int attr;
        boolean dir;
        long cluster, size;
        long[] recOffs;          // byte offsets of this entry's records (long-name pieces, then the short entry)
    }

    private static final long EOC = 0x0FFFFFFFL;

    final DevIO io;
    private final Log log;
    long volOff = -1;
    int bps, spc, nfats;
    long resv, fatSz, rootCluster, fatStartB, dataStartB, clusterB, countClusters;
    private int fsInfoSec;
    private long nextFree = 2;
    private boolean fsInfoDone;

    Fat32(DevIO io, Log log) {
        this.io = io;
        this.log = log;
    }

    // ------------------------------------------------------------------ mounting

    static boolean looksLikeFat32(byte[] b) {
        if (b.length < 512) return false;
        int bps = (b[11] & 0xFF) | ((b[12] & 0xFF) << 8);
        int spc = b[13] & 0xFF;
        int nfats = b[16] & 0xFF;
        long fatSz = le32(b, 36) & 0xFFFFFFFFL;
        boolean pow2 = bps >= 512 && bps <= 4096 && (bps & (bps - 1)) == 0;
        boolean spcOk = spc > 0 && (spc & (spc - 1)) == 0;
        return pow2 && spcOk && (nfats == 1 || nfats == 2) && fatSz > 0 && (b[510] & 0xFF) == 0x55 && (b[511] & 0xFF) == 0xAA;
    }

    private static String hex(byte[] b, int o, int n) {
        StringBuilder sb = new StringBuilder();
        for (int i = o; i < o + n && i < b.length; i++) sb.append(String.format("%02X ", b[i] & 0xFF));
        return sb.toString();
    }

    void mount() throws Exception {
        byte[] s0 = io.read(0, 4096);
        log.say("sector 0 starts: " + hex(s0, 0, 16));
        if (looksLikeFat32(s0)) {
            volOff = 0;
            log.say("sector 0 is itself a FAT32 boot sector (no partition table)");
        } else {
            for (int i = 0; i < 4 && volOff < 0; i++) {
                int e = 0x1BE + 16 * i;
                int type = s0[e + 4] & 0xFF;
                long lba = le32(s0, e + 8) & 0xFFFFFFFFL;
                long len = le32(s0, e + 12) & 0xFFFFFFFFL;
                log.say(String.format("partition %d: type 0x%02X start LBA %d length %d", i + 1, type, lba, len));
                if (type == 0 || lba == 0) continue;
                long[] units = {io.bs, 512};
                for (long u : units) {
                    long off = lba * u;
                    if (off + 4096 > (long) Integer.MAX_VALUE * 4096) continue;
                    byte[] b;
                    try {
                        b = io.read(off, 4096);
                    } catch (Exception ex) {
                        continue;
                    }
                    if (looksLikeFat32(b)) {
                        volOff = off;
                        log.say("  FAT32 boot sector at byte offset " + off + " (LBA counted in " + u + "-byte units)");
                        break;
                    }
                }
            }
        }
        if (volOff < 0) throw new Exception("no FAT32 volume found");
        byte[] b = io.read(volOff, 4096);
        bps = (b[11] & 0xFF) | ((b[12] & 0xFF) << 8);
        spc = b[13] & 0xFF;
        resv = (b[14] & 0xFF) | ((b[15] & 0xFF) << 8);
        nfats = b[16] & 0xFF;
        long tot16 = (b[19] & 0xFF) | ((b[20] & 0xFF) << 8);
        long tot = tot16 != 0 ? tot16 : (le32(b, 32) & 0xFFFFFFFFL);
        fatSz = le32(b, 36) & 0xFFFFFFFFL;
        rootCluster = le32(b, 44) & 0xFFFFFFFFL;
        fsInfoSec = (b[48] & 0xFF) | ((b[49] & 0xFF) << 8);
        fatStartB = volOff + resv * bps;
        dataStartB = fatStartB + nfats * fatSz * bps;
        clusterB = (long) spc * bps;
        countClusters = (tot - resv - nfats * fatSz) / spc;
        if (countClusters < 65525) throw new Exception("volume has " + countClusters + " clusters: that is FAT12/16, not FAT32");
        log.say("FAT32: " + bps + " B/sector, " + spc + " sectors/cluster (" + clusterB + " B), " + countClusters
                + " clusters, root cluster " + rootCluster + ", label '" + ascii(b, 71, 11).trim() + "'");
    }

    // ------------------------------------------------------------------ FAT

    private long dataOff(long c) {
        return dataStartB + (c - 2) * clusterB;
    }

    long fatGet(long c) throws Exception {
        return le32(io.read(fatStartB + c * 4, 4), 0) & 0x0FFFFFFFL;
    }

    private void fatSet(long c, long v) throws Exception {
        byte[] old = io.read(fatStartB + c * 4, 4);
        long keep = le32(old, 0) & 0xF0000000L;
        byte[] e = new byte[4];
        put32(e, 0, (v & 0x0FFFFFFFL) | keep);
        for (int i = 0; i < nfats; i++) io.write(fatStartB + i * fatSz * bps + c * 4, e, 0, 4);
    }

    long[] chain(long first) throws Exception {
        List<Long> l = new ArrayList<>();
        long c = first;
        while (c >= 2 && c <= countClusters + 1 && l.size() <= countClusters) {
            l.add(c);
            c = fatGet(c);
        }
        long[] out = new long[l.size()];
        for (int i = 0; i < out.length; i++) out[i] = l.get(i);
        return out;
    }

    /** Allocates n free clusters, preferring a contiguous run, links them into one chain, ends it with EOC. */
    private long[] alloc(int n) throws Exception {
        touch();
        long[] got = new long[n];
        int have = 0;
        long c = nextFree < 2 || nextFree > countClusters + 1 ? 2 : nextFree;
        long start = c;
        boolean wrapped = false;
        final int page = 16384 / 4;
        while (have < n) {
            long pageStart = (c / page) * page;
            byte[] p = io.read(fatStartB + pageStart * 4, page * 4);
            boolean stop = false;
            for (long k = Math.max(pageStart, c); k < pageStart + page && have < n; k++) {
                if (k < 2) continue;
                if (k > countClusters + 1) break;
                if (wrapped && k >= start) {        // back where we began: nothing left to look at
                    stop = true;
                    break;
                }
                if ((le32(p, (int) ((k - pageStart) * 4)) & 0x0FFFFFFF) == 0) got[have++] = k;
            }
            if (have >= n || stop) break;
            c = pageStart + page;
            if (c > countClusters + 1) {
                if (wrapped) break;
                wrapped = true;
                c = 2;
            } else if (wrapped && c > start) {
                break;
            }
        }
        if (have < n) throw new IOException("disk full (needed " + n + " clusters, found " + have + ")");
        for (int i = 0; i < n; i++) fatSet(got[i], i < n - 1 ? got[i + 1] : EOC);
        nextFree = got[n - 1] + 1;
        return got;
    }

    private void freeChain(long first) throws Exception {
        touch();
        long[] ch = chain(first);
        for (long c : ch) fatSet(c, 0);
        if (ch.length > 0 && ch[0] < nextFree) nextFree = ch[0];
    }

    private void touch() throws Exception {
        if (fsInfoDone) return;
        fsInfoDone = true;
        if (fsInfoSec == 0 || fsInfoSec == 0xFFFF) return;
        long off = volOff + (long) fsInfoSec * bps;
        byte[] s = io.read(off, 512);
        if (le32(s, 0) == 0x41615252 && le32(s, 484) == 0x61417272) {
            byte[] ff = {-1, -1, -1, -1};
            io.write(off + 488, ff, 0, 4);      // free cluster count: unknown
            io.write(off + 492, ff, 0, 4);      // next free cluster: unknown
        }
    }

    // ------------------------------------------------------------------ directories

    private byte[] readDirBytes(long[] ch) throws Exception {
        byte[] d = new byte[(int) (ch.length * clusterB)];
        for (int i = 0; i < ch.length; i++) {
            byte[] c = io.read(dataOff(ch[i]), (int) clusterB);
            System.arraycopy(c, 0, d, (int) (i * clusterB), (int) clusterB);
        }
        return d;
    }

    private long recOff(long[] ch, int idx) {
        long b = idx * 32L;
        return dataOff(ch[(int) (b / clusterB)]) + b % clusterB;
    }

    List<Ent> list(long dirCluster) throws Exception {
        long[] ch = chain(dirCluster);
        byte[] d = readDirBytes(ch);
        List<Ent> out = new ArrayList<>();
        StringBuilder lfn = new StringBuilder();
        List<Long> offs = new ArrayList<>();
        for (int i = 0; i * 32 + 32 <= d.length; i++) {
            int o = i * 32;
            int first = d[o] & 0xFF;
            if (first == 0) break;
            if (first == 0xE5) {
                lfn.setLength(0);
                offs.clear();
                continue;
            }
            int attr = d[o + 11] & 0xFF;
            if (attr == 0x0F) {
                StringBuilder piece = new StringBuilder();
                int[][] spans = {{1, 5}, {14, 6}, {28, 2}};
                for (int[] sp : spans)
                    for (int k = 0; k < sp[1]; k++) {
                        int ch2 = (d[o + sp[0] + 2 * k] & 0xFF) | ((d[o + sp[0] + 2 * k + 1] & 0xFF) << 8);
                        if (ch2 == 0 || ch2 == 0xFFFF) break;
                        piece.append((char) ch2);
                    }
                lfn.insert(0, piece);
                offs.add(recOff(ch, i));
                continue;
            }
            if ((attr & 0x08) != 0) {
                lfn.setLength(0);
                offs.clear();
                continue;
            }
            Ent e = new Ent();
            if (lfn.length() > 0) {
                e.name = lfn.toString();
            } else {
                String base = ascii(d, o, 8).trim(), ext = ascii(d, o + 8, 3).trim();
                int nt = d[o + 12] & 0xFF;
                if ((nt & 0x08) != 0) base = base.toLowerCase();
                if ((nt & 0x10) != 0) ext = ext.toLowerCase();
                e.name = ext.isEmpty() ? base : base + "." + ext;
            }
            offs.add(recOff(ch, i));
            e.recOffs = new long[offs.size()];
            for (int k = 0; k < e.recOffs.length; k++) e.recOffs[k] = offs.get(k);
            lfn.setLength(0);
            offs.clear();
            if (e.name.equals(".") || e.name.equals("..")) continue;
            e.attr = attr;
            e.dir = (attr & 0x10) != 0;
            e.cluster = ((d[o + 20] & 0xFFL) << 16) | ((d[o + 21] & 0xFFL) << 24) | (d[o + 26] & 0xFFL) | ((d[o + 27] & 0xFFL) << 8);
            e.size = le32(d, o + 28) & 0xFFFFFFFFL;
            out.add(e);
        }
        return out;
    }

    static Ent find(List<Ent> l, String name) {
        for (Ent e : l) if (e.name.equalsIgnoreCase(name)) return e;
        return null;
    }

    Ent root() {
        Ent e = new Ent();
        e.name = "";
        e.attr = 0x10;
        e.dir = true;
        e.cluster = rootCluster;
        return e;
    }

    /** Looks up "a/b/c" from the root; null if any part is missing. */
    Ent resolve(String path) throws Exception {
        Ent cur = root();
        for (String part : path.split("[/\\\\]")) {
            if (part.isEmpty()) continue;
            if (!cur.dir) return null;
            cur = find(list(cur.cluster), part);
            if (cur == null) return null;
        }
        return cur;
    }

    /** Creates every missing folder of "a/b/c" and returns the last one. */
    Ent mkdirs(String path) throws Exception {
        Ent cur = root();
        for (String part : path.split("[/\\\\]")) {
            if (part.isEmpty()) continue;
            Ent next = find(list(cur.cluster), part);
            if (next == null) next = mkdir(cur.cluster, part);
            else if (!next.dir) throw new IOException(part + " exists and is a file");
            cur = next;
        }
        return cur;
    }

    // ------------------------------------------------------------------ names

    private static final String SHORT_OK = "$%'-_@~`!(){}^#&";

    private static boolean shortChar(char c) {
        return (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || SHORT_OK.indexOf(c) >= 0;
    }

    private static boolean exact(String s, int max) {
        if (s.length() > max) return false;
        for (int i = 0; i < s.length(); i++) if (!shortChar(s.charAt(i))) return false;
        return true;
    }

    private static String clean(String s, int max) {
        StringBuilder sb = new StringBuilder();
        for (char c : s.toUpperCase().toCharArray()) {
            if (c == ' ' || c == '.') continue;
            sb.append(shortChar(c) ? c : '_');
            if (sb.length() >= max) break;
        }
        return sb.toString();
    }

    private static byte[] pad11(String base, String ext) {
        byte[] b = new byte[11];
        java.util.Arrays.fill(b, (byte) ' ');
        for (int i = 0; i < base.length() && i < 8; i++) b[i] = (byte) base.charAt(i);
        for (int i = 0; i < ext.length() && i < 3; i++) b[8 + i] = (byte) ext.charAt(i);
        return b;
    }

    /** Returns {short 11 bytes} and whether long-name records are needed. */
    private static Object[] makeName(String name, Set<String> used) {
        int dot = name.lastIndexOf('.');
        String base = dot > 0 ? name.substring(0, dot) : name;
        String ext = dot > 0 ? name.substring(dot + 1) : "";
        if (!base.isEmpty() && exact(base, 8) && exact(ext, 3) && !name.endsWith(".")) {
            byte[] s = pad11(base, ext);
            if (!used.contains(key(s))) return new Object[]{s, false};
        }
        String cb = clean(dot > 0 ? base : name, 64), ce = clean(ext, 3);
        if (cb.isEmpty()) cb = "_";
        for (int n = 1; n < 1000000; n++) {
            String tail = "~" + n;
            String b = cb.substring(0, Math.min(cb.length(), 8 - tail.length())) + tail;
            byte[] s = pad11(b, ce);
            if (!used.contains(key(s))) return new Object[]{s, true};
        }
        throw new IllegalStateException("no free short name");
    }

    private static String key(byte[] s11) {
        return new String(s11, java.nio.charset.StandardCharsets.ISO_8859_1);
    }

    private static int checksum(byte[] s11) {
        int sum = 0;
        for (byte b : s11) sum = (((sum & 1) << 7) | ((sum & 0xFF) >> 1)) + (b & 0xFF) & 0xFF;
        return sum;
    }

    private static int[] dosNow() {
        Calendar c = Calendar.getInstance();
        int date = ((Math.max(c.get(Calendar.YEAR), 1980) - 1980) << 9) | ((c.get(Calendar.MONTH) + 1) << 5) | c.get(Calendar.DAY_OF_MONTH);
        int time = (c.get(Calendar.HOUR_OF_DAY) << 11) | (c.get(Calendar.MINUTE) << 5) | (c.get(Calendar.SECOND) / 2);
        return new int[]{date, time};
    }

    private void zeroCluster(long c) throws Exception {
        io.write(dataOff(c), new byte[(int) clusterB], 0, (int) clusterB);
    }

    private Ent createEntry(long dir, String name, int attr, long cluster, long size) throws Exception {
        if (name.isEmpty() || name.length() > 255) throw new IOException("bad file name");
        for (char c : name.toCharArray())
            if ("\\/:*?\"<>|".indexOf(c) >= 0 || c < 32) throw new IOException("character not allowed in a FAT name: " + c);
        if (name.endsWith(" ") || name.endsWith(".")) throw new IOException("a FAT name can't end with a space or dot: " + name);
        List<Ent> existing = list(dir);
        if (find(existing, name) != null) throw new IOException("already exists: " + name);
        Set<String> used = new HashSet<>();
        for (Ent e : existing) {
            byte[] sn = shortOf(e);
            if (sn != null) used.add(key(sn));
        }
        Object[] nm = makeName(name, used);
        byte[] s11 = (byte[]) nm[0];
        boolean needLfn = (Boolean) nm[1];
        int pieces = needLfn ? (name.length() + 12) / 13 : 0;
        int need = pieces + 1;

        byte[] rec = new byte[need * 32];
        for (int p = 0; p < pieces; p++) {                // highest piece first on disk
            int idx = pieces - 1 - p;
            int o = p * 32;
            rec[o] = (byte) ((idx + 1) | (p == 0 ? 0x40 : 0));
            rec[o + 11] = 0x0F;
            rec[o + 13] = (byte) checksum(s11);
            for (int k = 0; k < 13; k++) {
                int pos = idx * 13 + k;
                int ch = pos < name.length() ? name.charAt(pos) : (pos == name.length() ? 0 : 0xFFFF);
                int[] offs = {1, 3, 5, 7, 9, 14, 16, 18, 20, 22, 24, 28, 30};
                rec[o + offs[k]] = (byte) ch;
                rec[o + offs[k] + 1] = (byte) (ch >> 8);
            }
        }
        int so = pieces * 32;
        System.arraycopy(s11, 0, rec, so, 11);
        rec[so + 11] = (byte) attr;
        int[] now = dosNow();
        put16(rec, so + 14, now[1]);
        put16(rec, so + 16, now[0]);
        put16(rec, so + 18, now[0]);
        put16(rec, so + 20, (int) (cluster >> 16));
        put16(rec, so + 22, now[1]);
        put16(rec, so + 24, now[0]);
        put16(rec, so + 26, (int) (cluster & 0xFFFF));
        put32(rec, so + 28, size);

        // find `need` consecutive free records
        long[] ch = chain(dir);
        byte[] d = readDirBytes(ch);
        int total = d.length / 32, slot = -1, run = -1;
        for (int i = 0; i < total; i++) {
            int f = d[i * 32] & 0xFF;
            if (f == 0) {
                slot = run >= 0 ? run : i;
                break;
            }
            if (f == 0xE5) {
                if (run < 0) run = i;
                if (i - run + 1 >= need) {
                    slot = run;
                    break;
                }
            } else {
                run = -1;
            }
        }
        if (slot < 0) slot = run >= 0 ? run : total;
        if (slot + need > total) {                          // directory needs to grow
            int extraRecords = slot + need - total;
            int extra = (int) ((extraRecords * 32L + clusterB - 1) / clusterB);
            long[] add = alloc(extra);
            for (long c : add) zeroCluster(c);
            fatSet(ch[ch.length - 1], add[0]);
            ch = chain(dir);
        }
        for (int r = 0; r < need; r++) io.write(recOff(ch, slot + r), rec, r * 32, 32);

        Ent e = new Ent();
        e.name = name;
        e.attr = attr;
        e.dir = (attr & 0x10) != 0;
        e.cluster = cluster;
        e.size = size;
        e.recOffs = new long[need];
        for (int r = 0; r < need; r++) e.recOffs[r] = recOff(ch, slot + r);
        return e;
    }

    private byte[] shortOf(Ent e) throws Exception {
        return io.read(e.recOffs[e.recOffs.length - 1], 11);
    }

    // ------------------------------------------------------------------ writing

    Ent mkdir(long parent, String name) throws Exception {
        touch();
        long c = alloc(1)[0];
        zeroCluster(c);
        byte[] r = new byte[64];
        java.util.Arrays.fill(r, 0, 11, (byte) ' ');
        r[0] = '.';
        java.util.Arrays.fill(r, 32, 43, (byte) ' ');
        r[32] = '.';
        r[33] = '.';
        int[] now = dosNow();
        for (int k = 0; k < 2; k++) {
            int o = k * 32;
            long cl = k == 0 ? c : (parent == rootCluster ? 0 : parent);
            r[o + 11] = 0x10;
            put16(r, o + 14, now[1]);
            put16(r, o + 16, now[0]);
            put16(r, o + 18, now[0]);
            put16(r, o + 20, (int) (cl >> 16));
            put16(r, o + 22, now[1]);
            put16(r, o + 24, now[0]);
            put16(r, o + 26, (int) (cl & 0xFFFF));
        }
        io.write(dataOff(c), r, 0, 64);
        Ent e;
        try {
            e = createEntry(parent, name, 0x10, c, 0);
        } catch (Exception ex) {
            freeChain(c);
            throw ex;
        }
        io.flush();
        return e;
    }

    /** Creates or replaces a file with `size` bytes read from `in`. */
    Ent putFile(long dir, String name, InputStream in, long size) throws Exception {
        if (size > 0xFFFFFFFFL) throw new IOException("file too big for FAT32");
        touch();
        int n = (int) ((size + clusterB - 1) / clusterB);
        long[] cl = n > 0 ? alloc(n) : new long[0];
        try {
            int i = 0;
            byte[] buf = new byte[(int) Math.min(clusterB * 64, Math.max(clusterB, 1 << 20))];
            long left = size;
            while (i < n) {
                int j = i;
                long maxRun = buf.length / clusterB;
                while (j + 1 < n && cl[j + 1] == cl[j] + 1 && (j + 1 - i) < maxRun) j++;
                int len = (int) ((j - i + 1) * clusterB);
                int want = (int) Math.min(len, left);
                int got = 0;
                while (got < want) {
                    int r = in.read(buf, got, want - got);
                    if (r < 0) throw new IOException("input ended " + (want - got) + " bytes early");
                    got += r;
                }
                if (want < len) java.util.Arrays.fill(buf, want, len, (byte) 0);
                io.write(dataOff(cl[i]), buf, 0, len);
                left -= want;
                i = j + 1;
            }
            Ent old = find(list(dir), name);
            if (old != null) {
                if (old.dir) throw new IOException(name + " is a folder");
                delete(old);
            }
            Ent e = createEntry(dir, name, 0x20, n > 0 ? cl[0] : 0, size);
            io.flush();
            return e;
        } catch (Exception ex) {
            if (n > 0) freeChain(cl[0]);
            io.flush();
            throw ex;
        }
    }

    Ent putFile(long dir, String name, byte[] data) throws Exception {
        return putFile(dir, name, new java.io.ByteArrayInputStream(data), data.length);
    }

    void delete(Ent e) throws Exception {
        touch();
        if (e.dir) {
            for (Ent c : list(e.cluster)) delete(c);
        }
        if (e.cluster >= 2) freeChain(e.cluster);
        byte[] del = {(byte) 0xE5};
        for (long off : e.recOffs) io.write(off, del, 0, 1);
        io.flush();
    }

    /** Moves/renames an entry (the target name must not exist). */
    Ent rename(Ent e, long newDir, String newName) throws Exception {
        touch();
        Ent n = createEntry(newDir, newName, e.attr, e.cluster, e.size);
        byte[] del = {(byte) 0xE5};
        for (long off : e.recOffs) io.write(off, del, 0, 1);
        if (e.dir && e.cluster >= 2) {                      // fix the folder's ".." entry
            long parent = newDir == rootCluster ? 0 : newDir;
            long dd = dataOff(e.cluster) + 32;
            byte[] p = new byte[4];
            put16(p, 0, (int) (parent >> 16));
            put16(p, 2, (int) (parent & 0xFFFF));
            io.write(dd + 20, p, 0, 2);
            io.write(dd + 26, p, 2, 2);
        }
        io.flush();
        return n;
    }

    // ------------------------------------------------------------------ reading

    byte[] readRange(Ent e, long off, int len) throws Exception {
        if (off >= e.size) return new byte[0];
        len = (int) Math.min(len, e.size - off);
        long[] ch = chain(e.cluster);
        byte[] out = new byte[len];
        int pos = 0;
        while (pos < len) {
            long cur = off + pos;
            int ci = (int) (cur / clusterB);
            int j = ci;
            long endByte = off + len;
            while (j + 1 < ch.length && ch[j + 1] == ch[j] + 1 && (j + 1) * clusterB < endByte && (j - ci) < 255) j++;
            long runEnd = Math.min((j + 1) * clusterB, endByte);
            int n = (int) (runEnd - cur);
            byte[] part = io.read(dataOff(ch[ci]) + cur % clusterB, n);
            System.arraycopy(part, 0, out, pos, n);
            pos += n;
        }
        return out;
    }

    byte[] readFile(Ent e, int max) throws Exception {
        return readRange(e, 0, (int) Math.min(max, e.size));
    }

    void copyOut(Ent e, OutputStream os) throws Exception {
        long off = 0;
        while (off < e.size) {
            byte[] b = readRange(e, off, 1 << 20);
            os.write(b);
            off += b.length;
        }
    }

    // ------------------------------------------------------------------ consistency check

    /** Walks the whole volume and returns problems found (an empty list means it is consistent). */
    List<String> verify(StringBuilder stats) throws Exception {
        List<String> bad = new ArrayList<>();
        // 1. every FAT copy identical
        long fatBytes = fatSz * bps;
        for (int f = 1; f < nfats; f++) {
            for (long o = 0; o < fatBytes; o += 1 << 20) {
                int n = (int) Math.min(1 << 20, fatBytes - o);
                byte[] a = io.read(fatStartB + o, n), b = io.read(fatStartB + f * fatBytes + o, n);
                if (!java.util.Arrays.equals(a, b)) {
                    bad.add("FAT copy " + f + " differs from FAT 0 near byte " + o);
                    break;
                }
            }
        }
        // 2. walk the tree
        boolean[] used = new boolean[(int) countClusters + 2];
        int[] counts = new int[2];
        walk(root(), used, bad, counts, true);
        // 3. compare with what the FAT says is allocated
        long allocated = 0, lost = 0;
        for (long c0 = 2; c0 <= countClusters + 1; c0 += 4096) {
            long n = Math.min(4096, countClusters + 2 - c0);
            byte[] p = io.read(fatStartB + c0 * 4, (int) n * 4);
            for (int k = 0; k < n; k++) {
                long v = le32(p, k * 4) & 0x0FFFFFFFL;
                if (v != 0) {
                    allocated++;
                    if (!used[(int) (c0 + k)] && v != 0x0FFFFFF7L) lost++;
                }
            }
        }
        if (lost > 0) bad.add(lost + " cluster(s) marked used in the FAT but not part of any file or folder");
        stats.append(counts[0]).append(" files, ").append(counts[1]).append(" folders, ").append(allocated).append(" clusters in use");
        return bad;
    }

    private void walk(Ent dirEnt, boolean[] used, List<String> bad, int[] counts, boolean isRoot) throws Exception {
        long[] ch = chain(dirEnt.cluster);
        if (ch.length == 0) {
            bad.add("folder '" + dirEnt.name + "' has no clusters");
            return;
        }
        for (long c : ch) {
            if (used[(int) c]) bad.add("cluster " + c + " used twice (folder '" + dirEnt.name + "')");
            used[(int) c] = true;
        }
        long last = fatGet(ch[ch.length - 1]);
        if (last < 0x0FFFFFF8L) bad.add("folder '" + dirEnt.name + "' chain does not end properly");
        if (!isRoot) {
            byte[] d = io.read(dataOff(ch[0]), 64);
            long self = ((d[20] & 0xFFL) << 16) | ((d[21] & 0xFFL) << 24) | (d[26] & 0xFFL) | ((d[27] & 0xFFL) << 8);
            if (d[0] != '.' || d[32] != '.' || d[33] != '.') bad.add("folder '" + dirEnt.name + "' lacks . and .. entries");
            if (self != dirEnt.cluster) bad.add("folder '" + dirEnt.name + "': '.' points to " + self + ", expected " + dirEnt.cluster);
        }
        for (Ent e : list(dirEnt.cluster)) {
            if (e.dir) {
                counts[1]++;
                if (e.cluster < 2) {
                    bad.add("folder '" + e.name + "' has no cluster");
                    continue;
                }
                walk(e, used, bad, counts, false);
            } else {
                counts[0]++;
                long expect = (e.size + clusterB - 1) / clusterB;
                if (e.cluster == 0 && e.size != 0) bad.add("file '" + e.name + "' has size " + e.size + " but no clusters");
                if (e.cluster >= 2) {
                    long[] fc = chain(e.cluster);
                    if (fc.length != expect) bad.add("file '" + e.name + "': " + fc.length + " clusters, expected " + expect);
                    for (long c : fc) {
                        if (used[(int) c]) bad.add("cluster " + c + " used twice (file '" + e.name + "')");
                        used[(int) c] = true;
                    }
                    if (fc.length > 0 && fatGet(fc[fc.length - 1]) < 0x0FFFFFF8L) bad.add("file '" + e.name + "' chain does not end properly");
                }
            }
        }
    }

    // ------------------------------------------------------------------ helpers

    static int le32(byte[] b, int o) {
        return (b[o] & 0xFF) | ((b[o + 1] & 0xFF) << 8) | ((b[o + 2] & 0xFF) << 16) | ((b[o + 3] & 0xFF) << 24);
    }

    static void put32(byte[] b, int o, long v) {
        b[o] = (byte) v;
        b[o + 1] = (byte) (v >> 8);
        b[o + 2] = (byte) (v >> 16);
        b[o + 3] = (byte) (v >> 24);
    }

    static void put16(byte[] b, int o, int v) {
        b[o] = (byte) v;
        b[o + 1] = (byte) (v >> 8);
    }

    static String ascii(byte[] b, int o, int n) {
        StringBuilder sb = new StringBuilder();
        for (int i = o; i < o + n && i < b.length; i++) sb.append(b[i] >= 32 && b[i] < 127 ? (char) b[i] : '.');
        return sb.toString();
    }
}
