package com.minijava;

/** Calendar utilities — fixture baseline ships the BUGGY isLeap (minijava-001). */
public final class YearUtil {
    private YearUtil() {
    }

    // Buggy baseline: century rule missing — 1900 is reported as a leap year.
    public static boolean isLeap(int year) {
        return year % 4 == 0;
    }

    public static int daysInMonth(int year, int month) {
        if (month == 2) {
            return isLeap(year) ? 29 : 28;
        }
        if (month == 4 || month == 6 || month == 9 || month == 11) {
            return 30;
        }
        if (month < 1 || month > 12) {
            return 0;
        }
        return 31;
    }
}
