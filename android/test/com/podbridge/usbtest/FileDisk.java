package com.podbridge.usbtest;

import java.io.RandomAccessFile;

/** A disk image file posing as a USB disk, for desktop tests. */
class FileDisk implements RawDisk {
    final RandomAccessFile f;
    final int bs;
    long reads, writes;

    FileDisk(String path, int bs) throws Exception {
        f = new RandomAccessFile(path, "rw");
        this.bs = bs;
    }

    public int blockSize() {
        return bs;
    }

    public byte[] readBlocks(long lba, int count) throws Exception {
        byte[] b = new byte[count * bs];
        f.seek(lba * bs);
        f.readFully(b);
        reads++;
        return b;
    }

    public void writeBlocks(long lba, byte[] data, int count) throws Exception {
        if (data.length != count * bs) throw new IllegalArgumentException("size mismatch");
        f.seek(lba * bs);
        f.write(data);
        writes++;
    }

    public int maxBlocksPerCommand() {
        return Math.max(1, 65536 / bs);
    }
}
