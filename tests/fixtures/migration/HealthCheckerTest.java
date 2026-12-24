package com.sandbox.app;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

// Characterization test written against the OLD API (behaviour pinned before migration).
class HealthCheckerTest {

    @Test
    void reportsUpForAValidHost() {
        assertEquals("UP", new HealthChecker("host-1").check());
    }

    @Test
    void reportsDownForABlankHost() {
        assertEquals("DOWN", new HealthChecker(" ").check());
    }
}
