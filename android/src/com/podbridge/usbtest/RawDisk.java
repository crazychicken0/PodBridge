package com.podbridge.usbtest;

/** A block device: a USB disk on the phone, or an image file in the desktop tests. */
interface RawDisk {
    int blockSize();

    byte[] readBlocks(long lba, int count) throws Exception;

    /** Writes count blocks (data.length == count * blockSize) starting at lba. */
    void writeBlocks(long lba, byte[] data, int count) throws Exception;

    /** Largest number of blocks worth moving in one command. */
    int maxBlocksPerCommand();
}
