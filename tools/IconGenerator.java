import javax.imageio.ImageIO;
import java.awt.AlphaComposite;
import java.awt.Color;
import java.awt.Graphics2D;
import java.awt.RenderingHints;
import java.awt.geom.Ellipse2D;
import java.awt.image.BufferedImage;
import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/**
 * Genere les icones Android (mipmaps + icones adaptatives) a partir d'une image.
 *
 * Utilisation (JDK 11+ / 17) :
 *   java -Djava.awt.headless=true tools/IconGenerator.java <icone.png|jpg> <resDir>
 *
 * Aucune dependance externe : utilise ImageIO du JDK.
 */
public class IconGenerator {
    private static final String[] DENSITIES = {"mdpi", "hdpi", "xhdpi", "xxhdpi", "xxxhdpi"};
    private static final int[] LEGACY_SIZES = {48, 72, 96, 144, 192};
    private static final int[] ADAPTIVE_SIZES = {108, 162, 216, 324, 432};
    private static final int WHITE = 0xFFFFFFFF;

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("Usage: java IconGenerator.java <icone.png|jpg> <resDir>");
            System.exit(2);
        }
        File inputFile = new File(args[0]);
        File resDir = new File(args[1]);
        if (!inputFile.isFile()) {
            System.err.println("Icone introuvable: " + inputFile.getAbsolutePath());
            System.exit(2);
        }
        BufferedImage raw = ImageIO.read(inputFile);
        if (raw == null) {
            System.err.println("Format d'image non reconnu (PNG/JPG attendu): "
                    + inputFile.getAbsolutePath());
            System.exit(2);
        }

        BufferedImage src = toArgb(raw);
        boolean padded = hasTransparentBorder(src);
        int background = padded ? WHITE : averageOpaqueBorder(src);
        String backgroundHex = String.format("#%06X", background & 0xFFFFFF);

        for (int i = 0; i < DENSITIES.length; i++) {
            File dir = new File(resDir, "mipmap-" + DENSITIES[i]);
            ensureDir(dir);
            BufferedImage legacy = renderLegacy(src, LEGACY_SIZES[i], background, padded, false);
            BufferedImage round = renderLegacy(src, LEGACY_SIZES[i], background, padded, true);
            BufferedImage foreground = renderAdaptiveForeground(src, ADAPTIVE_SIZES[i], padded);
            ImageIO.write(legacy, "png", new File(dir, "ic_launcher.png"));
            ImageIO.write(round, "png", new File(dir, "ic_launcher_round.png"));
            ImageIO.write(foreground, "png", new File(dir, "ic_launcher_custom_foreground.png"));
        }

        String adaptiveXml = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
                + "<adaptive-icon xmlns:android=\"http://schemas.android.com/apk/res/android\">\n"
                + "    <background android:drawable=\"@drawable/ic_launcher_custom_background\" />\n"
                + "    <foreground android:drawable=\"@mipmap/ic_launcher_custom_foreground\" />\n"
                + "</adaptive-icon>\n";
        File anydpi = new File(resDir, "mipmap-anydpi-v26");
        ensureDir(anydpi);
        writeText(new File(anydpi, "ic_launcher.xml"), adaptiveXml);
        writeText(new File(anydpi, "ic_launcher_round.xml"), adaptiveXml);

        String backgroundXml = "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
                + "<shape xmlns:android=\"http://schemas.android.com/apk/res/android\" "
                + "android:shape=\"rectangle\">\n"
                + "    <solid android:color=\"" + backgroundHex + "\" />\n"
                + "</shape>\n";
        File drawable = new File(resDir, "drawable");
        ensureDir(drawable);
        writeText(new File(drawable, "ic_launcher_custom_background.xml"), backgroundXml);

        System.out.println("IconGenerator: mode=" + (padded ? "logo" : "plein-cadre")
                + ", fond=" + backgroundHex + ", icones generees dans " + resDir.getAbsolutePath());
    }

    private static void ensureDir(File dir) {
        if (!dir.exists() && !dir.mkdirs()) {
            throw new IllegalStateException("Impossible de creer le dossier " + dir);
        }
    }

    private static void writeText(File file, String content) throws Exception {
        Files.write(file.toPath(), content.getBytes(StandardCharsets.UTF_8));
    }

    private static BufferedImage toArgb(BufferedImage raw) {
        BufferedImage out = new BufferedImage(raw.getWidth(), raw.getHeight(),
                BufferedImage.TYPE_INT_ARGB);
        Graphics2D g = out.createGraphics();
        g.setComposite(AlphaComposite.Src);
        g.drawImage(raw, 0, 0, null);
        g.dispose();
        return out;
    }

    private static boolean hasTransparentBorder(BufferedImage img) {
        int w = img.getWidth();
        int h = img.getHeight();
        int transparent = 0;
        int total = 0;
        int step = Math.max(1, Math.min(w, h) / 128);
        for (int x = 0; x < w; x += step) {
            for (int y = 0; y < h; y += step) {
                if (x > 2 && x < w - 3 && y > 2 && y < h - 3) {
                    continue;
                }
                int alpha = (img.getRGB(x, y) >>> 24) & 0xFF;
                total++;
                if (alpha < 200) {
                    transparent++;
                }
            }
        }
        return total > 0 && transparent * 100 / total > 8;
    }

    private static int averageOpaqueBorder(BufferedImage img) {
        int w = img.getWidth();
        int h = img.getHeight();
        long r = 0, g = 0, b = 0, count = 0;
        int step = Math.max(1, Math.min(w, h) / 128);
        for (int x = 0; x < w; x += step) {
            for (int y = 0; y < h; y += step) {
                if (x > 2 && x < w - 3 && y > 2 && y < h - 3) {
                    continue;
                }
                int argb = img.getRGB(x, y);
                int alpha = (argb >>> 24) & 0xFF;
                if (alpha >= 200) {
                    r += (argb >> 16) & 0xFF;
                    g += (argb >> 8) & 0xFF;
                    b += argb & 0xFF;
                    count++;
                }
            }
        }
        if (count == 0) {
            return WHITE;
        }
        int rr = (int) (r / count);
        int gg = (int) (g / count);
        int bb = (int) (b / count);
        return 0xFF000000 | (rr << 16) | (gg << 8) | bb;
    }

    private static BufferedImage renderLegacy(BufferedImage src, int size, int background,
                                              boolean padded, boolean round) {
        BufferedImage out = new BufferedImage(size, size, BufferedImage.TYPE_INT_ARGB);
        Graphics2D g = out.createGraphics();
        applyHints(g);
        if (round) {
            g.setClip(new Ellipse2D.Float(0, 0, size, size));
        }
        g.setColor(new Color(background, true));
        g.fillRect(0, 0, size, size);
        drawSource(g, src, size, padded ? 0.86 : 1.0);
        g.dispose();
        return out;
    }

    private static BufferedImage renderAdaptiveForeground(BufferedImage src, int size,
                                                          boolean padded) {
        BufferedImage out = new BufferedImage(size, size, BufferedImage.TYPE_INT_ARGB);
        Graphics2D g = out.createGraphics();
        applyHints(g);
        // Zone sure des icones adaptatives : ~66/108 dp. Un logo transpose est
        // centre dans 72 % du calque pour rester lisible apres masquage.
        drawSource(g, src, size, padded ? 0.72 : 1.0);
        g.dispose();
        return out;
    }

    private static void applyHints(Graphics2D g) {
        g.setRenderingHint(RenderingHints.KEY_INTERPOLATION,
                RenderingHints.VALUE_INTERPOLATION_BICUBIC);
        g.setRenderingHint(RenderingHints.KEY_RENDERING,
                RenderingHints.VALUE_RENDER_QUALITY);
        g.setRenderingHint(RenderingHints.KEY_ANTIALIASING,
                RenderingHints.VALUE_ANTIALIAS_ON);
        g.setRenderingHint(RenderingHints.KEY_ALPHA_INTERPOLATION,
                RenderingHints.VALUE_ALPHA_INTERPOLATION_QUALITY);
    }

    private static void drawSource(Graphics2D g, BufferedImage src, int canvas, double fraction) {
        int w = src.getWidth();
        int h = src.getHeight();
        int side = Math.min(w, h);
        int sx = (w - side) / 2;
        int sy = (h - side) / 2;
        int target = Math.max(1, (int) Math.round(canvas * fraction));
        int offset = (canvas - target) / 2;
        g.drawImage(src, offset, offset, offset + target, offset + target,
                sx, sy, sx + side, sy + side, null);
    }
}
