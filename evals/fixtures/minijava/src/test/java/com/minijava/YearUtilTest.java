package com.minijava;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import org.junit.jupiter.api.Test;

/** Golden tests for minijava-001 (shipped with the fixture; code patches may not touch these). */
class YearUtilTest {

    @Test
    void test_century_years() {
        // Issue #7: century years are leap only when divisible by 400.
        assertFalse(YearUtil.isLeap(1900), "1900 is NOT a leap year (divisible by 100 but not 400)");
        assertTrue(YearUtil.isLeap(2000), "2000 IS a leap year (divisible by 400)");
    }

    @Test
    void test_regular_years() {
        assertTrue(YearUtil.isLeap(2024), "2024 is a leap year");
        assertFalse(YearUtil.isLeap(2023), "2023 is not a leap year");
    }

    @Test
    void test_february() {
        assertEquals(29, YearUtil.daysInMonth(2024, 2), "leap February has 29 days");
        assertEquals(28, YearUtil.daysInMonth(2023, 2), "common February has 28 days");
    }

    @Test
    void test_other_months() {
        assertEquals(31, YearUtil.daysInMonth(2024, 1), "January has 31 days");
        assertEquals(30, YearUtil.daysInMonth(2024, 4), "April has 30 days");
    }

    @Test
    void test_month_out_of_range() {
        assertEquals(0, YearUtil.daysInMonth(2024, 13), "month 13 is invalid -> 0");
        assertEquals(0, YearUtil.daysInMonth(2024, 0), "month 0 is invalid -> 0");
    }
}
