package com.example.reverseshell2;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.Build;
import android.util.Log;

import java.util.UUID;

/**
 * Gerer l'identifiant unique de l'appareil (deviceId).
 * Genere un UUID au premier lancement et le persiste dans SharedPreferences.
 * Un seul APK installe sur plusieurs appareils produit ainsi des deviceId differents,
 * permettant au serveur de router chaque connexion vers le bon terminal.
 */
public class DeviceIdManager {
    private static final String TAG = "DeviceIdManager";
    private static final String PREFS_NAME = "ebolarat_prefs";
    private static final String KEY_DEVICE_ID = "device_id";

    private static String sDeviceId = null;

    /**
     * Retourne le deviceId de l'appareil, le creant si necessaire.
     */
    public static String getDeviceId(Context context) {
        if (sDeviceId != null) {
            return sDeviceId;
        }
        SharedPreferences prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String id = prefs.getString(KEY_DEVICE_ID, null);
        if (id == null || id.isEmpty()) {
            id = UUID.randomUUID().toString();
            prefs.edit().putString(KEY_DEVICE_ID, id).apply();
            Log.d(TAG, "Nouveau deviceId genere: " + id);
        } else {
            Log.d(TAG, "deviceId recupere: " + id);
        }
        sDeviceId = id;
        return id;
    }

    public static void clear(Context context) {
        sDeviceId = null;
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .edit().remove(KEY_DEVICE_ID).apply();
    }
}
