package com.ultikits.test;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertEquals;

class HelloTest {
    @Test
    void greetReturnsExpectedString() {
        assertEquals("UltiKits CI OK", new Hello().greet());
    }
}
