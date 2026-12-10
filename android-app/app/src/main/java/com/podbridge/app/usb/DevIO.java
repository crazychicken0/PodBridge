package com.podbridge.app.usb;

import java.util.HashMap;
import java.util.Map;
import java.util.TreeSet;

/**
 * Byte-addressed, write-back block cache over a RawDisk. Handles any alignment (512 or 4096-byte
 * blocks), reads missing blocks in big runs and writes dirty blocks in big sorted runs.
 */
class DevIO {
    final RawDisk disk;
    final int bs;
    private final Map<Long, byte[]> cache = new HashMap<>();
    private final TreeSet<Long> dirty = new TreeSet<>();
    private final int maxBlocks;
    private final int runBlocks;

    DevIO(RawDisk d) {
        disk = d;
        bs = d.blockSize();
        maxBlocks = Math.max(64, (8 << 20) / bs);
        runBlocks = Math.max(1, d.maxBlocksPerCommand());
    }

    byte[] read(long off, int len) throws Exception {
        if (len == 0) return new byte[0];
        long first = off / bs, last = (off + len - 1) / bs;
        // fetch missing blocks in runs
        long b = first;
        while (b <= last) {
            if (cache.containsKey(b)) {
                b++;
                continue;
            }
            long e = b;
            while (e + 1 <= last && !cache.containsKey(e + 1) && (e + 1 - b) < runBlocks) e++;
            int n = (int) (e - b + 1);
            byte[] data = disk.readBlocks(b, n);
            for (int i = 0; i < n; i++) {
                byte[] blk = new byte[bs];
                System.arraycopy(data, i * bs, blk, 0, bs);
                cache.put(b + i, blk);
            }
            b = e + 1;
        }
        byte[] out = new byte[len];
        int pos = 0;
        for (long k = first; k <= last; k++) {
            byte[] blk = cache.get(k);
            int from = (int) (k == first ? off - first * bs : 0);
            int n = Math.min(bs - from, len - pos);
            System.arraycopy(blk, from, out, pos, n);
            pos += n;
        }
        trim();
        return out;
    }

    void write(long off, byte[] buf, int boff, int len) throws Exception {
        if (len == 0) return;
        long first = off / bs, last = (off + len - 1) / bs;
        int pos = boff;
        for (long k = first; k <= last; k++) {
            int from = (int) (k == first ? off - first * bs : 0);
            int n = Math.min(bs - from, boff + len - pos);
            byte[] blk = cache.get(k);
            if (blk == null) {
                if (n == bs) {
                    blk = new byte[bs];                       // whole block replaced: no need to read it
                } else {
                    blk = disk.readBlocks(k, 1);
                }
                cache.put(k, blk);
            }
            System.arraycopy(buf, pos, blk, from, n);
            dirty.add(k);
            pos += n;
        }
        trim();
    }

    void flush() throws Exception {
        Long[] ks = dirty.toArray(new Long[0]);
        int i = 0;
        while (i < ks.length) {
            int j = i;
            while (j + 1 < ks.length && ks[j + 1] == ks[j] + 1 && (j + 1 - i) < runBlocks) j++;
            int n = j - i + 1;
            byte[] data = new byte[n * bs];
            for (int k = 0; k < n; k++) System.arraycopy(cache.get(ks[i + k]), 0, data, k * bs, bs);
            disk.writeBlocks(ks[i], data, n);
            i = j + 1;
        }
        dirty.clear();
    }

    private void trim() throws Exception {
        if (cache.size() > maxBlocks) {
            flush();
            cache.clear();
        }
    }
}
