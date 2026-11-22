package com.minijava;

/** Reference fix (t63 scripted smoke only — never synced into the agent world). */
public final class YearUtilFixed {
    private YearUtilFixed() {
    }

    public static boolean isLeap(int year) {
        return year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    }
}
