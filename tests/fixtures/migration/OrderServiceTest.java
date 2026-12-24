package com.sandbox.app;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

import com.sandbox.api.Client;
import com.sandbox.api.ClientConfig;
import org.junit.jupiter.api.Test;

class OrderServiceTest {

    @Test
    void placesOrder() {
        OrderService service = new OrderService(
                Client.open(ClientConfig.builder().host("host-1").build()));
        assertEquals("OK:ORDER:A1:3", service.placeOrder("A1", 3));
    }

    @Test
    void zeroQuantityThrows() {
        OrderService service = new OrderService(Client.open(ClientConfig.builder().host("host-1").build()));
        assertThrows(IllegalArgumentException.class, () -> service.placeOrder("A1", 0));
    }

    @Test
    void blankHostThrows() {
        assertThrows(IllegalArgumentException.class,
                () -> new OrderService(Client.open(ClientConfig.builder().host(" ").build())));
    }
}
