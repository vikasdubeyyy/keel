package com.sandbox.app;

import com.sandbox.api.Client;
import com.sandbox.api.Message;

public class OrderService {
    private final Client client;

    public OrderService(Client client) {
        this.client = client;
    }

    public String placeOrder(String id, int qty) {
        if (qty <= 0) {
            throw new IllegalArgumentException("qty must be positive");
        }
        return client.send(Message.of("ORDER:" + id + ":" + qty)).body();
    }

    public void shutdown() {
        client.close();
    }
}
