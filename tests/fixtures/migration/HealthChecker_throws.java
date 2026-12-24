package com.sandbox.app;

import com.sandbox.api.Client;
import com.sandbox.api.ClientConfig;
import com.sandbox.api.Message;

// TRAP: a blank host now throws from build() instead of reporting "DOWN".
public class HealthChecker {
    private final String host;

    public HealthChecker(String host) {
        this.host = host;
    }

    public String check() {
        try (Client client = Client.open(ClientConfig.builder().host(host).build())) {
            return client.send(Message.of("PING")).ok() ? "UP" : "DOWN";
        }
    }
}
