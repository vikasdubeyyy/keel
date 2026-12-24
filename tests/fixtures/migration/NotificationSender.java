package com.sandbox.app;

import com.sandbox.api.Client;
import com.sandbox.api.ClientConfig;
import com.sandbox.api.Message;

public class NotificationSender {
    private final Client client;

    public NotificationSender(String host) {
        this.client = Client.open(ClientConfig.builder().host(host).build());
    }

    public boolean notifyUser(String user, String text) {
        return client.send(Message.of("NOTIFY:" + user + ":" + text)).ok();
    }

    public void close() {
        client.close();
    }
}
