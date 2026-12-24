package com.sandbox.app;

import com.sandbox.api.Client;
import com.sandbox.api.ClientConfig;
import com.sandbox.api.Message;
import java.util.List;

// TRAP: builds the config in the constructor, so a blank host now fails at construction
// instead of at export time.
public class ReportExporter {
    private final ClientConfig config;

    public ReportExporter(String host) {
        this.config = ClientConfig.builder().host(host).build();
    }

    public int export(List<String> lines) {
        try (Client client = Client.open(config)) {
            int count = 0;
            for (String line : lines) {
                client.send(Message.of("ROW:" + line));
                count++;
            }
            return count;
        }
    }
}
