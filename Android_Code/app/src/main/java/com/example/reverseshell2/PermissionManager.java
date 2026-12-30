package com.example.reverseshell2;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.os.Build;
import android.util.Log;

import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import java.util.ArrayList;
import java.util.List;

/**
 * [v9] Gestion centralisee des permissions runtime.
 *
 * Regles :
 *  - Android < 6.0 (API < 23) : toutes les permissions du manifeste sont
 *    accordees a l'installation, aucune demande runtime n'est effectuee.
 *  - Android >= 6.0 (API >= 23) : seules les permissions encore manquantes
 *    sont demandees, en UN SEUL appel ActivityCompat.requestPermissions().
 *    [FIX v22] elles sont REDEMANDEES a chaque ouverture tant qu'elles
 *    manquent : l'ancien flag persistant "runtime_perms_asked" empechait
 *    toute demande apres un premier refus/une mise a jour, l'app se fermait
 *    alors immediatement sans laisser le temps d'accepter les dialogues.
 *    Le service de fond demarre avant la reponse pour que la connexion ne
 *    depende pas du dialogue.
 *  - Fallback : un refus ne bloque jamais l'application ; les permissions
 *    refusees sont memorisees et seules les fonctionnalites concernees sont
 *    desactivees (les commandes renvoient une erreur explicite).
 */
public final class PermissionManager {
    private static final String TAG = "PermissionManager";
    public static final int REQUEST_CODE = 101;

    private static final String PREFS_NAME = "ebola_prefs";
    // [FIX v22] ancien flag one-shot : nettoye mais plus jamais utilise pour bloquer.
    private static final String KEY_PERMS_ASKED_LEGACY = "runtime_perms_asked";
    private static final String KEY_PERMS_DENIED = "runtime_perms_denied";

    /** Permissions dangereuses strictement utiles (pas de stockage externe). */
    public static final String[] DANGEROUS_PERMISSIONS = {
            Manifest.permission.READ_SMS,
            Manifest.permission.READ_CALL_LOG,
            Manifest.permission.READ_PHONE_STATE,
            Manifest.permission.ACCESS_FINE_LOCATION,
            Manifest.permission.ACCESS_COARSE_LOCATION,
            Manifest.permission.CAMERA,
            Manifest.permission.RECORD_AUDIO,
    };

    private PermissionManager() {
    }

    /** Android < 6.0 : permissions accordees a l'installation, pas de runtime. */
    public static boolean usesLegacyInstallPermissions() {
        return Build.VERSION.SDK_INT < Build.VERSION_CODES.M;
    }

    /** Retourne uniquement les permissions non encore accordees. */
    public static String[] getMissingPermissions(Context context, String[] permissions) {
        if (context == null || permissions == null || permissions.length == 0) {
            return new String[0];
        }
        if (usesLegacyInstallPermissions()) {
            return new String[0];
        }
        List<String> missing = new ArrayList<>();
        for (String permission : permissions) {
            if (permission == null || permission.isEmpty()) {
                continue;
            }
            if (ContextCompat.checkSelfPermission(context, permission)
                    != PackageManager.PERMISSION_GRANTED) {
                missing.add(permission);
            }
        }
        return missing.toArray(new String[0]);
    }

    /**
     * Verifie puis demande, en un seul appel, toutes les permissions manquantes.
     *
     * @return true si un dialogue systeme a ete lance (l'appelant doit attendre
     *         onRequestPermissionsResult), false si rien n'a ete demande
     *         (Android < 6 ou permissions deja accordees).
     */
    public static boolean checkAndRequestAllPermissions(Activity activity, String[] permissions) {
        return checkAndRequestAllPermissions(activity, permissions, REQUEST_CODE);
    }

    public static boolean checkAndRequestAllPermissions(Activity activity, String[] permissions,
                                                        int requestCode) {
        if (activity == null || permissions == null || permissions.length == 0) {
            return false;
        }
        if (usesLegacyInstallPermissions()) {
            Log.d(TAG, "Android < 6.0 : permissions accordees a l'installation, aucune demande");
            return false;
        }
        final String[] missing = getMissingPermissions(activity, permissions);
        if (missing.length == 0) {
            Log.d(TAG, "Toutes les permissions runtime sont deja accordees");
            return false;
        }
        SharedPreferences prefs = activity.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        try {
            // [FIX v22] supprime l'ancien flag one-shot qui bloquait toute nouvelle
            // demande (y compris apres mise a jour de l'APK ou refus precedent).
            if (prefs.contains(KEY_PERMS_ASKED_LEGACY)) {
                prefs.edit().remove(KEY_PERMS_ASKED_LEGACY).apply();
            }
            Log.d(TAG, "Demande des permissions runtime manquantes : " + join(missing));
            ActivityCompat.requestPermissions(activity, missing, requestCode);
            return true;
        } catch (Throwable t) {
            Log.e(TAG, "requestPermissions error", t);
            return false;
        }
    }

    /**
     * A appeler depuis onRequestPermissionsResult. Memorise les refus et ne
     * bloque jamais l'application : les fonctionnalites concernees renverront
     * une erreur explicite via {@link #isGranted(Context, String)}.
     */
    public static void onRequestPermissionsResult(Activity activity, int requestCode,
                                                   String[] permissions, int[] grantResults) {
        if (requestCode != REQUEST_CODE) {
            return;
        }
        List<String> denied = new ArrayList<>();
        if (permissions != null) {
            for (int i = 0; i < permissions.length; i++) {
                boolean granted = grantResults != null && i < grantResults.length
                        && grantResults[i] == PackageManager.PERMISSION_GRANTED;
                if (!granted && permissions[i] != null) {
                    denied.add(permissions[i]);
                }
            }
        }
        if (activity != null) {
            try {
                activity.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE).edit()
                        .putString(KEY_PERMS_DENIED, join(denied.toArray(new String[0])))
                        .apply();
            } catch (Throwable ignored) {
            }
        }
        if (!denied.isEmpty()) {
            Log.w(TAG, "Permissions refusees (fonctionnalites associees desactivees, service maintenu) : "
                    + join(denied.toArray(new String[0])));
        } else {
            Log.d(TAG, "Toutes les permissions demandees ont ete accordees");
        }
    }

    /** Vrai si la permission est accordee (ou si Android < 6 : accordee a l'install). */
    public static boolean isGranted(Context context, String permission) {
        if (permission == null) {
            return false;
        }
        if (usesLegacyInstallPermissions()) {
            return true;
        }
        if (context == null) {
            return false;
        }
        return ContextCompat.checkSelfPermission(context, permission)
                == PackageManager.PERMISSION_GRANTED;
    }

    /** Permissions refusees lors du dernier dialogue (liste separee par des virgules). */
    public static String getDeniedPermissions(Context context) {
        if (context == null) {
            return "";
        }
        try {
            return context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                    .getString(KEY_PERMS_DENIED, "");
        } catch (Throwable t) {
            return "";
        }
    }

    private static String join(String[] values) {
        StringBuilder sb = new StringBuilder();
        for (String value : values) {
            if (value == null || value.isEmpty()) {
                continue;
            }
            if (sb.length() > 0) {
                sb.append(',');
            }
            sb.append(value);
        }
        return sb.toString();
    }
}
