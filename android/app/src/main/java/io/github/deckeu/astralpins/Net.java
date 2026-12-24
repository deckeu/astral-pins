package io.github.deckeu.astralpins;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.LinkedHashSet;
import java.util.Set;

/** The two requests understood by astral_phone.py, and the one for updates. No Android classes, so it can be tested on a PC. */
final class Net {
    static final int PORT = 47125;
    private static final byte[] PROBE = "astral-pins?".getBytes(StandardCharsets.US_ASCII);
    private static final int MAX_BODY = 64 * 1024;

    interface Found { void on(String address, String json); }

    static final class Reply {
        final int status;
        final String body;
        Reply(int status, String body) { this.status = status; this.body = body; }
    }

    /** Asks every PC on the local networks to answer, and reports answers for waitMs. */
    static void find(int waitMs, Found found) throws IOException {
        try (DatagramSocket s = new DatagramSocket()) {
            s.setBroadcast(true);
            Set<InetAddress> targets = new LinkedHashSet<>();
            targets.add(InetAddress.getByName("255.255.255.255"));
            for (NetworkInterface n : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!n.isUp() || n.isLoopback()) continue;
                for (InterfaceAddress a : n.getInterfaceAddresses())
                    if (a.getBroadcast() != null) targets.add(a.getBroadcast());
            }
            int sent = 0;
            IOException failure = null;
            for (InetAddress t : targets) {
                try {
                    s.send(new DatagramPacket(PROBE, PROBE.length, t, PORT));
                    sent++;
                } catch (IOException e) {           // e.g. an interface without a route
                    failure = e;
                }
            }
            if (sent == 0 && failure != null) throw failure;
            long end = System.nanoTime() + waitMs * 1_000_000L;
            byte[] buf = new byte[1024];
            while (true) {
                int left = (int) ((end - System.nanoTime()) / 1_000_000L);
                if (left <= 0) return;
                s.setSoTimeout(left);
                DatagramPacket p = new DatagramPacket(buf, buf.length);
                try {
                    s.receive(p);
                } catch (SocketTimeoutException e) {
                    return;
                }
                found.on(p.getAddress().getHostAddress(),
                        new String(p.getData(), 0, p.getLength(), StandardCharsets.UTF_8));
            }
        }
    }

    static Reply state(String host, int port, String code) throws IOException {
        HttpURLConnection c = (HttpURLConnection)
                new URL("http", host, port, "/v1/state").openConnection();
        c.setRequestProperty("Authorization", "Bearer " + code);
        return get(c, 3000);
    }

    /** GitHub's description of the newest release. */
    static Reply latestRelease() throws IOException {
        HttpURLConnection c = (HttpURLConnection)
                new URL("https://api.github.com/repos/deckeu/astral-pins/releases/latest").openConnection();
        c.setRequestProperty("User-Agent", "astral-pins");
        c.setRequestProperty("Accept", "application/vnd.github+json");
        return get(c, 10_000);
    }

    private static Reply get(HttpURLConnection c, int timeoutMs) throws IOException {
        c.setConnectTimeout(timeoutMs);
        c.setReadTimeout(timeoutMs);
        c.setUseCaches(false);
        c.setInstanceFollowRedirects(false);
        int status = c.getResponseCode();
        try (InputStream in = status < 400 ? c.getInputStream() : c.getErrorStream()) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[4096];
            for (int n; in != null && (n = in.read(buf)) > 0; ) {
                out.write(buf, 0, n);
                if (out.size() > MAX_BODY) throw new IOException("reply too long");
            }
            return new Reply(status, out.toString("UTF-8"));
        }
    }

    private Net() {}
}
