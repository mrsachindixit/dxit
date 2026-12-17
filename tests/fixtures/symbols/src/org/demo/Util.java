package org.demo;

public class Util {
    public static String abbreviate(String s, int max) {
        return s.length() <= max ? s : s.substring(0, max) + "...";
    }

    public static int twice(Shapes shapes) {
        return shapes.area(2) * 2;
    }
}
