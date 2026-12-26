package com.example.reverseshell2.Payloads;

import android.content.Context;
import android.os.Vibrator;

public class vibrate {

    Context context;

    public vibrate(Context context) {
        this.context = context;
    }

    public void vib(int i) {
        try {
            Vibrator vibrator = (Vibrator) context.getSystemService(Context.VIBRATOR_SERVICE);
            if (vibrator == null || !vibrator.hasVibrator()) {
                return;
            }
            for (int k = 0; k < i; k++) {
                vibrator.vibrate(500);
                Thread.sleep(800);
            }
        } catch (Exception e) {
            // pas de vibreur / permission : on n'interrompt pas la commande
        }
    }
}
