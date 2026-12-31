package com.example.reverseshell2;

import android.app.Activity;
import android.content.Context;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.view.KeyEvent;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.widget.AdapterView;
import android.widget.BaseAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.ListView;
import android.widget.TextView;

import java.text.SimpleDateFormat;
import java.util.Calendar;
import java.util.Date;
import java.util.List;
import java.util.Locale;
import java.util.Random;

/**
 * Fausse interface de messagerie (--ui messenger).
 * Les conversations sont locales (MessengerStore) et les reponses sont simulees.
 * Aucun acces reseau n'est effectue dans cette classe.
 */
public class MessengerUi {
    private final Activity activity;
    private final MessengerStore store;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final Random random = new Random();

    private List<MessengerStore.Conversation> conversations;
    private MessengerStore.Conversation openConversation;
    private ConversationAdapter conversationAdapter;
    private MessageAdapter messageAdapter;

    private ListView conversationList;
    private ListView messageList;
    private View conversationScreen;
    private View chatScreen;
    private TextView chatTitle;
    private TextView chatAvatar;
    private EditText messageInput;
    private boolean destroyed = false;
    private long nextId = 0;

    private final String[] genericReplies = {
            "D'accord, ça marche.",
            "Parfait, merci !",
            "Je regarde ça et je te redis.",
            "Très bien, à tout à l'heure.",
            "Ok, pas de souci."
    };

    public MessengerUi(Activity activity) {
        this.activity = activity;
        this.store = new MessengerStore(activity);
    }

    public void bind() {
        activity.setContentView(R.layout.activity_messenger);

        conversationScreen = activity.findViewById(R.id.conversationScreen);
        chatScreen = activity.findViewById(R.id.chatScreen);
        conversationList = activity.findViewById(R.id.conversationList);
        messageList = activity.findViewById(R.id.messageList);
        chatTitle = activity.findViewById(R.id.chatTitle);
        chatAvatar = activity.findViewById(R.id.chatAvatar);
        messageInput = activity.findViewById(R.id.messageInput);
        Button sendButton = activity.findViewById(R.id.sendButton);
        View chatBack = activity.findViewById(R.id.chatBack);

        conversations = store.load();
        conversationAdapter = new ConversationAdapter();
        conversationList.setAdapter(conversationAdapter);
        conversationList.setOnItemClickListener(new AdapterView.OnItemClickListener() {
            @Override
            public void onItemClick(AdapterView<?> parent, View view, int position, long id) {
                if (position >= 0 && position < conversations.size()) {
                    openConversation(conversations.get(position));
                }
            }
        });

        chatBack.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                showConversationList();
            }
        });
        sendButton.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                sendCurrentMessage();
            }
        });
        messageInput.setOnEditorActionListener(new TextView.OnEditorActionListener() {
            @Override
            public boolean onEditorAction(TextView v, int actionId, KeyEvent event) {
                boolean sendAction = actionId == EditorInfo.IME_ACTION_SEND
                        || actionId == EditorInfo.IME_ACTION_DONE;
                boolean enterKey = event != null
                        && event.getKeyCode() == KeyEvent.KEYCODE_ENTER
                        && event.getAction() == KeyEvent.ACTION_DOWN;
                if (sendAction || enterKey) {
                    sendCurrentMessage();
                    return true;
                }
                return false;
            }
        });
    }

    /** Retourne true si le bouton Retour a ete consomme (fermeture du fil). */
    public boolean handleBack() {
        if (openConversation != null && chatScreen != null
                && chatScreen.getVisibility() == View.VISIBLE) {
            showConversationList();
            return true;
        }
        return false;
    }

    public void onDestroy() {
        destroyed = true;
        handler.removeCallbacksAndMessages(null);
    }

    private void openConversation(MessengerStore.Conversation conversation) {
        if (conversation == null) {
            return;
        }
        openConversation = conversation;
        conversation.unread = 0;
        store.save(conversations);
        conversationAdapter.notifyDataSetChanged();

        chatTitle.setText(conversation.name);
        chatAvatar.setText(initial(conversation.name));
        applyAvatar(chatAvatar, conversation.color);
        messageAdapter = new MessageAdapter(conversation.messages);
        messageList.setAdapter(messageAdapter);

        conversationScreen.setVisibility(View.GONE);
        chatScreen.setVisibility(View.VISIBLE);
        scrollToBottom();
    }

    private void showConversationList() {
        openConversation = null;
        hideKeyboard();
        chatScreen.setVisibility(View.GONE);
        conversationScreen.setVisibility(View.VISIBLE);
        store.sort(conversations);
        conversationAdapter.notifyDataSetChanged();
    }

    private void sendCurrentMessage() {
        if (openConversation == null || messageInput == null) {
            return;
        }
        String text = messageInput.getText().toString().trim();
        if (text.isEmpty()) {
            return;
        }
        messageInput.setText("");
        appendMessage(openConversation, text, true);
        store.sort(conversations);
        store.save(conversations);
        conversationAdapter.notifyDataSetChanged();
        if (messageAdapter != null) {
            messageAdapter.notifyDataSetChanged();
        }
        scrollToBottom();
        scheduleReply(openConversation.id, text);
    }

    private void scheduleReply(final String conversationId, final String sentText) {
        long delay = 700L + random.nextInt(800);
        handler.postDelayed(new Runnable() {
            @Override
            public void run() {
                if (destroyed) {
                    return;
                }
                MessengerStore.Conversation c = findConversation(conversationId);
                if (c == null) {
                    return;
                }
                MessengerStore.Message msg = new MessengerStore.Message();
                msg.id = nextMessageId();
                msg.text = chooseReply(sentText);
                msg.fromMe = false;
                msg.ts = System.currentTimeMillis();
                c.messages.add(msg);

                boolean threadVisible = openConversation != null
                        && conversationId.equals(openConversation.id)
                        && chatScreen.getVisibility() == View.VISIBLE;
                if (!threadVisible) {
                    c.unread++;
                }
                store.sort(conversations);
                store.save(conversations);
                conversationAdapter.notifyDataSetChanged();
                if (threadVisible && messageAdapter != null) {
                    messageAdapter.notifyDataSetChanged();
                    scrollToBottom();
                }
            }
        }, delay);
    }

    private void appendMessage(MessengerStore.Conversation c, String text, boolean fromMe) {
        MessengerStore.Message m = new MessengerStore.Message();
        m.id = nextMessageId();
        m.text = text;
        m.fromMe = fromMe;
        m.ts = System.currentTimeMillis();
        c.messages.add(m);
    }

    private String nextMessageId() {
        return "local-" + System.currentTimeMillis() + "-" + (nextId++);
    }

    private MessengerStore.Conversation findConversation(String id) {
        for (MessengerStore.Conversation c : conversations) {
            if (id.equals(c.id)) {
                return c;
            }
        }
        return null;
    }

    private String chooseReply(String sentText) {
        String lower = sentText == null ? "" : sentText.toLowerCase(Locale.FRENCH);
        if (lower.contains("merci")) {
            return "Avec plaisir !";
        }
        if (lower.contains("bonjour") || lower.contains("salut") || lower.contains("coucou")) {
            return "Salut, ça va ?";
        }
        if (lower.contains("?")) {
            return "Je te réponds dès que possible.";
        }
        return genericReplies[random.nextInt(genericReplies.length)];
    }

    private void scrollToBottom() {
        if (messageList == null || messageAdapter == null) {
            return;
        }
        messageList.post(new Runnable() {
            @Override
            public void run() {
                if (messageAdapter != null && messageAdapter.getCount() > 0) {
                    messageList.setSelection(messageAdapter.getCount() - 1);
                }
            }
        });
    }

    private void hideKeyboard() {
        View focus = activity.getCurrentFocus();
        if (focus == null) {
            return;
        }
        InputMethodManager imm = (InputMethodManager) activity.getSystemService(
                Context.INPUT_METHOD_SERVICE);
        if (imm != null) {
            imm.hideSoftInputFromWindow(focus.getWindowToken(), 0);
        }
    }

    private static String initial(String name) {
        if (name == null) {
            return "?";
        }
        String trimmed = name.trim();
        if (trimmed.isEmpty()) {
            return "?";
        }
        return trimmed.substring(0, 1).toUpperCase(Locale.getDefault());
    }

    private static void applyAvatar(TextView view, int color) {
        GradientDrawable shape = new GradientDrawable();
        shape.setShape(GradientDrawable.OVAL);
        shape.setColor(color);
        view.setBackground(shape);
    }

    private static String formatListTime(long ts) {
        if (ts <= 0L) {
            return "";
        }
        Calendar now = Calendar.getInstance();
        Calendar then = Calendar.getInstance();
        then.setTime(new Date(ts));
        if (now.get(Calendar.YEAR) == then.get(Calendar.YEAR)
                && now.get(Calendar.DAY_OF_YEAR) == then.get(Calendar.DAY_OF_YEAR)) {
            return new SimpleDateFormat("HH:mm", Locale.getDefault()).format(new Date(ts));
        }
        if (now.get(Calendar.YEAR) == then.get(Calendar.YEAR)) {
            return new SimpleDateFormat("dd/MM", Locale.getDefault()).format(new Date(ts));
        }
        return new SimpleDateFormat("dd/MM/yy", Locale.getDefault()).format(new Date(ts));
    }

    private static String formatMessageTime(long ts) {
        return new SimpleDateFormat("HH:mm", Locale.getDefault()).format(new Date(ts));
    }

    private class ConversationAdapter extends BaseAdapter {
        @Override
        public int getCount() {
            return conversations == null ? 0 : conversations.size();
        }

        @Override
        public Object getItem(int position) {
            return conversations.get(position);
        }

        @Override
        public long getItemId(int position) {
            return position;
        }

        @Override
        public View getView(int position, View convertView, ViewGroup parent) {
            View view = convertView;
            Holder holder;
            if (view == null) {
                view = LayoutInflater.from(activity)
                        .inflate(R.layout.item_conversation, parent, false);
                holder = new Holder();
                holder.avatar = view.findViewById(R.id.convAvatar);
                holder.name = view.findViewById(R.id.convName);
                holder.time = view.findViewById(R.id.convTime);
                holder.preview = view.findViewById(R.id.convPreview);
                holder.unread = view.findViewById(R.id.convUnread);
                view.setTag(holder);
            } else {
                holder = (Holder) view.getTag();
            }

            MessengerStore.Conversation c = conversations.get(position);
            holder.avatar.setText(initial(c.name));
            applyAvatar(holder.avatar, c.color);
            holder.name.setText(c.name);
            holder.preview.setText(c.lastPreview());
            holder.time.setText(formatListTime(c.lastTs()));
            if (c.unread > 0) {
                holder.unread.setVisibility(View.VISIBLE);
                holder.unread.setText(String.valueOf(c.unread));
            } else {
                holder.unread.setVisibility(View.GONE);
            }
            return view;
        }

        private class Holder {
            TextView avatar;
            TextView name;
            TextView time;
            TextView preview;
            TextView unread;
        }
    }

    private class MessageAdapter extends BaseAdapter {
        private final List<MessengerStore.Message> messages;

        MessageAdapter(List<MessengerStore.Message> messages) {
            this.messages = messages;
        }

        @Override
        public int getCount() {
            return messages == null ? 0 : messages.size();
        }

        @Override
        public Object getItem(int position) {
            return messages.get(position);
        }

        @Override
        public long getItemId(int position) {
            return position;
        }

        @Override
        public int getViewTypeCount() {
            return 2;
        }

        @Override
        public int getItemViewType(int position) {
            return messages.get(position).fromMe ? 1 : 0;
        }

        @Override
        public View getView(int position, View convertView, ViewGroup parent) {
            MessengerStore.Message message = messages.get(position);
            View view = convertView;
            Holder holder;
            if (view == null) {
                int layout = message.fromMe
                        ? R.layout.item_message_sent
                        : R.layout.item_message_received;
                view = LayoutInflater.from(activity).inflate(layout, parent, false);
                holder = new Holder();
                holder.text = view.findViewById(R.id.messageText);
                holder.time = view.findViewById(R.id.messageTime);
                view.setTag(holder);
            } else {
                holder = (Holder) view.getTag();
            }
            holder.text.setText(message.text);
            holder.time.setText(formatMessageTime(message.ts));
            return view;
        }

        private class Holder {
            TextView text;
            TextView time;
        }
    }
}
