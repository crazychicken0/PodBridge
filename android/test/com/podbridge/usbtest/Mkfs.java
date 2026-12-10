package com.podbridge.usbtest;

import java.io.RandomAccessFile;

/** Minimal FAT32 formatter for test images. */
class Mkfs {
    /**
     * @param bs        device block size (512 or 4096); also used as the FAT sector size
     * @param totalB    image size in bytes
     * @param mbr       put an MBR in front, with partition 1 starting at partLba (counted in bs-byte units)
     */
    static void format(String path, int bs, long totalB, boolean mbr, long partLba, int spc) throws Exception {
        try (RandomAccessFile f = new RandomAccessFile(path, "rw")) {
            f.setLength(0);
            f.setLength(totalB);
            long volOff = mbr ? partLba * bs : 0;
            long volSectors = (totalB - volOff) / bs;
            int resv = 32, nfats = 2;
            long clusters = (volSectors - resv) / spc;
            long fatSz = 0;
            for (int i = 0; i < 5; i++) {
                fatSz = ((clusters + 2) * 4 + bs - 1) / bs;
                clusters = (volSectors - resv - nfats * fatSz) / spc;
            }
            if (clusters < 65525) throw new IllegalArgumentException("too small for FAT32: " + clusters + " clusters");

            byte[] b = new byte[bs];
            b[0] = (byte) 0xEB;
            b[1] = 0x58;
            b[2] = (byte) 0x90;
            System.arraycopy("MSDOS5.0".getBytes(), 0, b, 3, 8);
            Fat32.put16(b, 11, bs);
            b[13] = (byte) spc;
            Fat32.put16(b, 14, resv);
            b[16] = (byte) nfats;
            b[21] = (byte) 0xF8;
            Fat32.put16(b, 24, 63);
            Fat32.put16(b, 26, 255);
            Fat32.put32(b, 28, mbr ? partLba : 0);
            Fat32.put32(b, 32, volSectors);
            Fat32.put32(b, 36, fatSz);
            Fat32.put32(b, 44, 2);
            Fat32.put16(b, 48, 1);
            Fat32.put16(b, 50, 6);
            b[64] = (byte) 0x80;
            b[66] = 0x29;
            Fat32.put32(b, 67, 0x1234ABCDL);
            System.arraycopy("TESTDISK   ".getBytes(), 0, b, 71, 11);
            System.arraycopy("FAT32   ".getBytes(), 0, b, 82, 8);
            b[510] = 0x55;
            b[511] = (byte) 0xAA;
            write(f, volOff, b);
            write(f, volOff + 6L * bs, b);

            byte[] fs = new byte[bs];
            Fat32.put32(fs, 0, 0x41615252L);
            Fat32.put32(fs, 484, 0x61417272L);
            Fat32.put32(fs, 488, clusters - 1);
            Fat32.put32(fs, 492, 3);
            fs[510] = 0x55;
            fs[511] = (byte) 0xAA;
            write(f, volOff + bs, fs);
            write(f, volOff + 7L * bs, fs);

            byte[] fat = new byte[bs];
            Fat32.put32(fat, 0, 0x0FFFFFF8L);
            Fat32.put32(fat, 4, 0x0FFFFFFFL);
            Fat32.put32(fat, 8, 0x0FFFFFFFL);       // root directory: one cluster
            for (int i = 0; i < nfats; i++) write(f, volOff + (resv + i * fatSz) * bs, fat);

            if (mbr) {
                byte[] m = new byte[bs];
                m[0x1BE] = (byte) 0x80;
                m[0x1BE + 4] = 0x0B;
                Fat32.put32(m, 0x1BE + 8, partLba);
                Fat32.put32(m, 0x1BE + 12, volSectors);
                m[510] = 0x55;
                m[511] = (byte) 0xAA;
                write(f, 0, m);
            }
        }
    }

    private static void write(RandomAccessFile f, long off, byte[] b) throws Exception {
        f.seek(off);
        f.write(b);
    }
}
