package demo;

import java.util.List;

/**
 * Sample type.
 */
public class Sample<T> implements Runnable {
    public static final String EMPTY = "";
    private int a, b;

    static {
        System.out.println("init");
    }

    public Sample() {
    }

    /** Doc for greet. */
    @Deprecated
    public String greet(final String name) throws IllegalStateException {
        Runnable r = new Runnable() {
            public void run() {
            }
        };
        return "hi " + name;
    }

    public String greet(String name, int times) {
        return name;
    }

    @Override
    public void run() {
    }

    interface Shape {
        double area();

        default String label() {
            return "shape";
        }
    }

    enum Color {
        RED, GREEN;

        Color pick() {
            return RED;
        }
    }

    record Point(int x, int y) {
    }

    @interface Tag {
        String value();
    }
}
