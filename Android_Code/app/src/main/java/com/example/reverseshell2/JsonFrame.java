package com.example.reverseshell2;

import android.util.Log;

import org.json.JSONObject;

import java.io.InputStream;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;

/**
 * Encodage / decodage des frames du protocole EbolaRAT multi-client.
 *
 * Format de frame :
 *   [4 octets : longueur du header JSON, big-endian]
 *   [N octets : header JSON UTF-8]
 *   [M octets : payload optionnel (binaire ou texte)]
 *
 * Exemple de header :
 *   {"clientId":"<deviceId>","sessionId":"<uuid>","action":"deviceInfo",
 *    "type":"command","payloadLength":123,"ts":1234567890}
 */
public class JsonFrame {
    private static final String TAG = "JsonFrame";
    private static final int HEADER_LEN_SIZE = 4;
    private static final int MAX_FRAME_SIZE = 10 * 1024 * 1024; // 10 Mo securite

    /**
     * Header d'une frame.
     */
    public static class Frame {
        public String clientId;
        public String sessionId;
        public String action;
        public String type;
        public long payloadLength;
        public long ts;
        public byte[] payload;
        public JSONObject extra; // champs supplementaires eventuels
    }

    /**
     * Envoie une frame complete sur le flux de sortie.
     */
    public static boolean send(OutputStream out, String clientId, String sessionId,
                               String action, String type, byte[] payload) {
        try {
            JSONObject header = new JSONObject();
            header.put("clientId", clientId);
            header.put("sessionId", sessionId);
            header.put("action", action);
            header.put("type", type);
            header.put("payloadLength", payload == null ? 0 : payload.length);
            header.put("ts", System.currentTimeMillis());

            byte[] headerBytes = header.toString().getBytes(StandardCharsets.UTF_8);
            byte[] lenBytes = ByteBuffer.allocate(HEADER_LEN_SIZE).putInt(headerBytes.length).array();

            out.write(lenBytes);
            out.write(headerBytes);
            if (payload != null && payload.length > 0) {
                out.write(payload);
            }
            out.flush();
            return true;
        } catch (Exception e) {
            Log.e(TAG, "send frame error", e);
            return false;
        }
    }

    /**
     * Envoie une frame texte (payload UTF-8).
     */
    public static boolean sendText(OutputStream out, String clientId, String sessionId,
                                   String action, String type, String text) {
        byte[] payload = text == null ? new byte[0] : text.getBytes(StandardCharsets.UTF_8);
        return send(out, clientId, sessionId, action, type, payload);
    }

    /**
     * Lit exactement n octets depuis un InputStream.
     * Retourne null si le flux est ferme avant d'avoir lu n octets.
     */
    public static byte[] readExact(InputStream in, int n) throws Exception {
        if (n < 0 || n > MAX_FRAME_SIZE) {
            throw new Exception("Invalid frame size: " + n);
        }
        byte[] buf = new byte[n];
        int read = 0;
        while (read < n) {
            int r = in.read(buf, read, n - read);
            if (r < 0) {
                return null; // fin de flux
            }
            read += r;
        }
        return buf;
    }

    /**
     * Lit une frame complete depuis un InputStream.
     * Retourne null si le flux est ferme.
     */
    public static Frame readFrame(InputStream in) throws Exception {
        byte[] lenBytes = readExact(in, HEADER_LEN_SIZE);
        if (lenBytes == null) {
            return null;
        }
        int headerLen = ByteBuffer.wrap(lenBytes).getInt();
        if (headerLen < 0 || headerLen > MAX_FRAME_SIZE) {
            throw new Exception("Invalid header length: " + headerLen);
        }

        byte[] headerBytes = readExact(in, headerLen);
        if (headerBytes == null) {
            return null;
        }

        JSONObject headerJson = new JSONObject(new String(headerBytes, StandardCharsets.UTF_8));
        Frame frame = new Frame();
        frame.clientId = headerJson.optString("clientId", "");
        frame.sessionId = headerJson.optString("sessionId", "");
        frame.action = headerJson.optString("action", "");
        frame.type = headerJson.optString("type", "command");
        frame.payloadLength = headerJson.optLong("payloadLength", 0);
        frame.ts = headerJson.optLong("ts", 0);
        frame.extra = headerJson.optJSONObject("extra");

        if (frame.payloadLength > 0) {
            frame.payload = readExact(in, (int) frame.payloadLength);
            if (frame.payload == null) {
                throw new Exception("Connection closed while reading payload");
            }
        } else {
            frame.payload = new byte[0];
        }
        return frame;
    }
}
