package com.example.reverseshell2;

import android.accessibilityservice.AccessibilityService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.provider.Settings;
import android.text.TextUtils;
import android.util.Log;
import android.view.accessibility.AccessibilityEvent;

/**
 * Service d'accessibilite minimal, sans lecture de contenu ni traitement
 * d'evenements : il expose uniquement la capacite systeme canTakeScreenshot
 * (Android 11 / API 30+) pour que les captures d'ecran non-root soient
 * silencieuses, sans dialogue MediaProjection ni permission d'overlay.
 *
 * L'utilisateur l'active UNE SEULE FOIS dans Parametres > Accessibilite ;
 * Android le maintient ensuite actif (y compris apres redemarrage).
 * Sur les appareils plus anciens (API < 30) le repli reste MediaProjection.
 */
public class EbolaAccessibilityService extends AccessibilityService {
    private static final String TAG = "EbolaAccessibility";
    private static volatile EbolaAccessibilityService instance;

    /** Instance liee par le systeme, null si le service n'est pas actif. */
    public static EbolaAccessibilityService getInstance() {
        return instance;
    }

    /** True si le service est actif (API 30+ et active dans les parametres). */
    public static boolean isEnabled(Context context) {
        if (context == null || Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
            return false;
        }
        if (instance != null) {
            return true;
        }
        try {
            String enabled = Settings.Secure.getString(context.getContentResolver(),
                    Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES);
            if (TextUtils.isEmpty(enabled)) {
                return false;
            }
            ComponentName cn = new ComponentName(context, EbolaAccessibilityService.class);
            String full = cn.flattenToString();
            String flat = cn.flattenToShortString();
            for (String item : enabled.split(":")) {
                String s = item.trim();
                if (s.equalsIgnoreCase(full) || s.equalsIgnoreCase(flat)) {
                    return true;
                }
            }
        } catch (Throwable t) {
            Log.w(TAG, "isEnabled: " + t);
        }
        return false;
    }

    @Override
    protected void onServiceConnected() {
        super.onServiceConnected();
        instance = this;
        Log.d(TAG, "service connecte");
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        // Aucun evenement n'est lu ni conserve.
    }

    @Override
    public void onInterrupt() {
    }

    @Override
    public boolean onUnbind(Intent intent) {
        if (instance == this) {
            instance = null;
        }
        return super.onUnbind(intent);
    }

    @Override
    public void onDestroy() {
        if (instance == this) {
            instance = null;
        }
        super.onDestroy();
    }
}
