package com.podbridge.usbtest;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Random;

/** Desktop test: java -cp out com.podbridge.usbtest.Fat32Test <workdir>. Prints PASS/FAIL per scenario. */
public class Fat32Test {
    static int failures = 0;

    static void check(boolean ok, String what) {
        if (!ok) {
            failures++;
            System.out.println("  FAIL: " + what);
        }
    }

    static String md5(byte[] b) throws Exception {
        StringBuilder sb = new StringBuilder();
        for (byte x : MessageDigest.getInstance("MD5").digest(b)) sb.append(String.format("%02x", x));
        return sb.toString();
    }

    static void verifyClean(Fat32 fat, String when) throws Exception {
        StringBuilder st = new StringBuilder();
        List<String> bad = fat.verify(st);
        System.out.println("  verify " + when + ": " + st + (bad.isEmpty() ? "  OK" : "  PROBLEMS " + bad));
        check(bad.isEmpty(), "consistency check " + when + ": " + bad);
    }

    public static void main(String[] a) throws Exception {
        String dir = a[0];
        // (name, block size, MBR, LBA, sectors per cluster, image MB)
        Object[][] scenarios = {
                {"512-superfloppy", 512, false, 0L, 1, 80},
                {"512-mbr", 512, true, 2048L, 2, 160},
                {"4096-superfloppy-1spc", 4096, false, 0L, 1, 300},
                {"4096-mbr-ipodlike", 4096, true, 63L, 4, 1200},
        };
        for (Object[] s : scenarios) run(dir, (String) s[0], (Integer) s[1], (Boolean) s[2], (Long) s[3], (Integer) s[4], (Integer) s[5]);
        System.out.println(failures == 0 ? "ALL PASSED" : failures + " FAILURE(S)");
        System.exit(failures == 0 ? 0 : 1);
    }

    static void run(String dir, String name, int bs, boolean mbr, long lba, int spc, int mb) throws Exception {
        System.out.println("== " + name);
        String img = dir + "\\" + name + ".img";
        Mkfs.format(img, bs, (long) mb << 20, mbr, lba, spc);
        FileDisk disk = new FileDisk(img, bs);
        Fat32.Log quiet = s -> { };
        Fat32 fat = new Fat32(new DevIO(disk), quiet);
        fat.mount();
        verifyClean(fat, "fresh");

        Random rnd = new Random(42);
        Map<String, byte[]> expect = new HashMap<>();   // path -> content
        long cb = fat.clusterB;
        int[] sizes = {0, 1, 511, 4095, (int) cb - 1, (int) cb, (int) cb + 1, 100000, 3 << 20, 20 << 20};
        Fat32.Ent music = fat.mkdirs("iPod_Control/Music/F00");
        for (int i = 0; i < sizes.length; i++) {
            byte[] d = new byte[sizes[i]];
            rnd.nextBytes(d);
            String n = "SONG" + i + "_" + sizes[i] + ".mp3";
            fat.putFile(music.cluster, n, d);
            expect.put("iPod_Control/Music/F00/" + n, d);
        }
        // naming cases
        String[] names = {"Long File Name One.mp3", "Long File Name Two.mp3", "Long File Name Three.mp3", "ABC.MP3", "abd.mp3",
                "UPPER.TXT", "mixedCase.Txt", "no extension", "dots.in.name.tar.gz", "Ünïcødé – 日本語.m4a", ".hidden",
                "a", "exactly8.123", "LONGERTHAN8.TXT", "x".repeat(100) + ".mp3", "y".repeat(250)};
        Fat32.Ent misc = fat.mkdirs("misc");
        for (String n : names) {
            byte[] d = new byte[rnd.nextInt(5000)];
            rnd.nextBytes(d);
            fat.putFile(misc.cluster, n, d);
            expect.put("misc/" + n, d);
        }
        // directory growth: many files
        Fat32.Ent many = fat.mkdirs("many/files");
        for (int i = 0; i < 400; i++) {
            byte[] d = new byte[rnd.nextInt(3000)];
            rnd.nextBytes(d);
            String n = String.format("Track number %04d with a long name.mp3", i);
            fat.putFile(many.cluster, n, d);
            expect.put("many/files/" + n, d);
        }
        verifyClean(fat, "after writes");
        compareAll(fat, expect, "after writes");

        // duplicate / error handling
        try {
            fat.mkdir(fat.root().cluster, "misc");
            check(false, "mkdir of existing folder should fail");
        } catch (java.io.IOException e) {
            // expected
        }

        // replace a file with a different size
        byte[] repl = new byte[777777];
        rnd.nextBytes(repl);
        fat.putFile(music.cluster, "SONG7_100000.mp3", repl);
        expect.put("iPod_Control/Music/F00/SONG7_100000.mp3", repl);
        // delete some
        for (int i = 0; i < 400; i += 3) {
            String n = String.format("Track number %04d with a long name.mp3", i);
            fat.delete(Fat32.find(fat.list(many.cluster), n));
            expect.remove("many/files/" + n);
        }
        fat.delete(fat.resolve("iPod_Control/Music/F00/SONG8_3145728.mp3"));
        expect.remove("iPod_Control/Music/F00/SONG8_3145728.mp3");
        verifyClean(fat, "after replace/delete");
        // reuse freed space and directory slots
        for (int i = 0; i < 100; i++) {
            byte[] d = new byte[rnd.nextInt(30000)];
            rnd.nextBytes(d);
            String n = "Reused " + i + ".mp3";
            fat.putFile(many.cluster, n, d);
            expect.put("many/files/" + n, d);
        }
        // rename within a folder, and move a file and a folder
        Fat32.Ent e1 = fat.resolve("misc/Long File Name One.mp3");
        fat.rename(e1, misc.cluster, "Renamed to something else entirely.mp3");
        expect.put("misc/Renamed to something else entirely.mp3", expect.remove("misc/Long File Name One.mp3"));
        Fat32.Ent e2 = fat.resolve("misc/mixedCase.Txt");
        fat.rename(e2, many.cluster, "Moved.txt");
        expect.put("many/files/Moved.txt", expect.remove("misc/mixedCase.Txt"));
        Fat32.Ent top = fat.mkdirs("movetest/sub");
        fat.putFile(top.cluster, "inner.bin", new byte[]{1, 2, 3});
        expect.put("movetest/sub/inner.bin", new byte[]{1, 2, 3});
        fat.rename(fat.resolve("movetest/sub"), fat.resolve("misc").cluster, "sub-moved");
        expect.put("misc/sub-moved/inner.bin", expect.remove("movetest/sub/inner.bin"));
        verifyClean(fat, "after rename/move");
        compareAll(fat, expect, "after rename/move");

        // fresh mount from the raw disk: nothing may depend on in-memory state
        disk.f.getFD().sync();
        FileDisk disk2 = new FileDisk(img, bs);
        Fat32 fat2 = new Fat32(new DevIO(disk2), quiet);
        fat2.mount();
        verifyClean(fat2, "after remount");
        compareAll(fat2, expect, "after remount");

        // fill the disk until it is full: must fail cleanly and stay consistent
        int filled = 0;
        Fat32.Ent big = fat2.mkdirs("fill");
        try {
            byte[] chunk = new byte[8 << 20];
            for (int i = 0; i < 400; i++) {
                fat2.putFile(big.cluster, "chunk" + i + ".bin", chunk);
                filled++;
            }
            check(false, "disk should have filled up");
        } catch (java.io.IOException e) {
            check(e.getMessage().contains("disk full"), "expected 'disk full', got " + e.getMessage());
        }
        System.out.println("  filled with " + filled + " x 8 MB files, then 'disk full' as expected");
        verifyClean(fat2, "after disk-full");
        // remove the filler and check space comes back
        for (Fat32.Ent e : fat2.list(big.cluster)) fat2.delete(e);
        fat2.delete(fat2.resolve("fill"));
        verifyClean(fat2, "after freeing");
        fat2.putFile(fat2.root().cluster, "after-free.bin", new byte[5 << 20]);
        check(fat2.resolve("after-free.bin").size == 5 << 20, "can write again after freeing");
        System.out.println("  device reads/writes: " + disk.reads + "/" + disk.writes);
        // leave only what the independent checker should see
        fat2.delete(fat2.resolve("after-free.bin"));
        Map<String, String> sums = new HashMap<>();
        for (Map.Entry<String, byte[]> e : expect.entrySet()) sums.put(e.getKey(), md5(e.getValue()));
        StringBuilder sb = new StringBuilder();
        for (Map.Entry<String, String> e : sums.entrySet()) sb.append(e.getValue()).append("  ").append(e.getKey()).append('\n');
        java.nio.file.Files.write(java.nio.file.Paths.get(dir + "\\" + name + ".md5"), sb.toString().getBytes("UTF-8"));
        disk2.f.getFD().sync();
    }

    static void compareAll(Fat32 fat, Map<String, byte[]> expect, String when) throws Exception {
        int bad = 0;
        for (Map.Entry<String, byte[]> e : expect.entrySet()) {
            Fat32.Ent f = fat.resolve(e.getKey());
            if (f == null) {
                bad++;
                System.out.println("  missing " + e.getKey());
                continue;
            }
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            fat.copyOut(f, bo);
            if (!Arrays.equals(bo.toByteArray(), e.getValue()) || f.size != e.getValue().length) {
                bad++;
                System.out.println("  content mismatch " + e.getKey());
            }
        }
        check(bad == 0, bad + " files wrong " + when);
        System.out.println("  compared " + expect.size() + " files " + when + ": " + (bad == 0 ? "all identical" : bad + " wrong"));
    }
}
