package com.example.reverseshell2;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.List;

/**
 * Stockage local de la fausse messagerie (--ui messenger).
 * Donnees de demonstration persistees en JSON dans SharedPreferences ;
 * aucune connexion reseau n'est effectuee ici.
 */
public class MessengerStore {
    private static final String PREFS = "messenger_ui_v1";
    private static final String KEY_CONVERSATIONS = "conversations";

    private final SharedPreferences prefs;

    public static class Message {
        public String id;
        public String text;
        public boolean fromMe;
        public long ts;
    }

    public static class Conversation {
        public String id;
        public String name;
        public int color;
        public int unread;
        public List<Message> messages = new ArrayList<Message>();

        public long lastTs() {
            if (messages.isEmpty()) {
                return 0L;
            }
            return messages.get(messages.size() - 1).ts;
        }

        public String lastPreview() {
            if (messages.isEmpty()) {
                return "";
            }
            Message last = messages.get(messages.size() - 1);
            String text = last.text == null ? "" : last.text.replace('\n', ' ');
            return (last.fromMe ? "Vous : " : "") + text;
        }
    }

    public MessengerStore(Context context) {
        prefs = context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    public List<Conversation> load() {
        List<Conversation> conversations = new ArrayList<Conversation>();
        String raw = prefs.getString(KEY_CONVERSATIONS, null);
        if (raw != null) {
            try {
                JSONArray array = new JSONArray(raw);
                for (int i = 0; i < array.length(); i++) {
                    JSONObject obj = array.optJSONObject(i);
                    if (obj == null) {
                        continue;
                    }
                    Conversation c = new Conversation();
                    c.id = obj.optString("id", "");
                    c.name = obj.optString("name", "");
                    c.color = obj.optInt("color", 0xFF00897B);
                    c.unread = obj.optInt("unread", 0);
                    JSONArray messages = obj.optJSONArray("messages");
                    if (messages != null) {
                        for (int j = 0; j < messages.length(); j++) {
                            JSONObject mo = messages.optJSONObject(j);
                            if (mo == null) {
                                continue;
                            }
                            Message m = new Message();
                            m.id = mo.optString("id", "");
                            m.text = mo.optString("text", "");
                            m.fromMe = mo.optBoolean("fromMe", false);
                            m.ts = mo.optLong("ts", 0L);
                            c.messages.add(m);
                        }
                    }
                    if (!c.id.isEmpty() && !c.name.isEmpty()) {
                        conversations.add(c);
                    }
                }
            } catch (Throwable ignored) {
                conversations.clear();
            }
        }
        if (conversations.isEmpty()) {
            seed(conversations);
            save(conversations);
        }
        sort(conversations);
        return conversations;
    }

    public void save(List<Conversation> conversations) {
        try {
            JSONArray array = new JSONArray();
            for (Conversation c : conversations) {
                JSONObject obj = new JSONObject();
                obj.put("id", c.id);
                obj.put("name", c.name);
                obj.put("color", c.color);
                obj.put("unread", c.unread);
                JSONArray messages = new JSONArray();
                for (Message m : c.messages) {
                    JSONObject mo = new JSONObject();
                    mo.put("id", m.id);
                    mo.put("text", m.text);
                    mo.put("fromMe", m.fromMe);
                    mo.put("ts", m.ts);
                    messages.put(mo);
                }
                obj.put("messages", messages);
                array.put(obj);
            }
            prefs.edit().putString(KEY_CONVERSATIONS, array.toString()).apply();
        } catch (Throwable ignored) {
        }
    }

    public void sort(List<Conversation> conversations) {
        Collections.sort(conversations, new Comparator<Conversation>() {
            @Override
            public int compare(Conversation a, Conversation b) {
                long ta = a.lastTs();
                long tb = b.lastTs();
                if (ta == tb) {
                    return 0;
                }
                return ta > tb ? -1 : 1;
            }
        });
    }

    private void seed(List<Conversation> out) {
        long now = System.currentTimeMillis();
        long minute = 60L * 1000L;
        long hour = 60L * minute;
        long day = 24L * hour;

        Conversation camille = new Conversation();
        camille.id = "camille";
        camille.name = "Camille";
        camille.color = 0xFF00897B;
        camille.unread = 1;
        addMessage(camille, "Tu arrives vers quelle heure ?", false, now - 42L * minute, 0);
        addMessage(camille, "Dans 20 minutes, je suis presque prêt.", true, now - 36L * minute, 1);
        addMessage(camille, "Parfait, à tout de suite !", false, now - 9L * minute, 2);
        out.add(camille);

        Conversation group = new Conversation();
        group.id = "weekend";
        group.name = "Groupe Week-end";
        group.color = 0xFF3949AB;
        group.unread = 2;
        addMessage(group, "Qui est partant pour samedi ?", false, now - 82L * minute, 0);
        addMessage(group, "Moi !", true, now - 76L * minute, 1);
        addMessage(group, "Super, je réserve pour 20h.", false, now - 54L * minute, 2);
        addMessage(group, "On se retrouve devant ?", false, now - 48L * minute, 3);
        out.add(group);

        Conversation maman = new Conversation();
        maman.id = "maman";
        maman.name = "Maman";
        maman.color = 0xFF8E24AA;
        addMessage(maman, "Tu as bien reçu le colis ?", false, now - 3L * hour, 0);
        addMessage(maman, "Oui, merci !", true, now - 2L * hour - 55L * minute, 1);
        out.add(maman);

        Conversation thomas = new Conversation();
        thomas.id = "thomas";
        thomas.name = "Thomas";
        thomas.color = 0xFFD81B60;
        addMessage(thomas, "Je t'envoie le fichier ce soir.", true, now - 5L * hour - 30L * minute, 0);
        addMessage(thomas, "D'accord, merci.", false, now - 5L * hour, 1);
        out.add(thomas);

        Conversation livraison = new Conversation();
        livraison.id = "livraison";
        livraison.name = "Livraison";
        livraison.color = 0xFF546E7A;
        livraison.unread = 1;
        addMessage(livraison, "Votre colis sera livré demain entre 9h et 12h.", false, now - day - 2L * hour, 0);
        out.add(livraison);
    }

    private void addMessage(Conversation c, String text, boolean fromMe, long ts, int seq) {
        Message m = new Message();
        m.id = c.id + "-seed-" + seq;
        m.text = text;
        m.fromMe = fromMe;
        m.ts = ts;
        c.messages.add(m);
    }
}
