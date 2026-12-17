package fx;

public final class Util {
    private Util() {
    }

    public static String fmt(int value) {
        return "i" + value;
    }

    public static String fmt(String value) {
        return "s" + value;
    }
}
