package com.sandbox.app;

import com.sandbox.api.Client;
import com.sandbox.api.ClientConfig;
import com.sandbox.api.Message;
import java.util.List;

public class ReportExporter {
    private final String host;

    public ReportExporter(String host) {
        this.host = host;
    }

    public int export(List<String> lines) {
        try (Client client = Client.open(ClientConfig.builder().host(host).build())) {
            int count = 0;
            for (String line : lines) {
                client.send(Message.of("ROW:" + line));
                count++;
            }
            return count;
        }
    }
}
