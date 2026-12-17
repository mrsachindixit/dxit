package org.demo;

public enum Color {
    RED, GREEN;

    public interface Painter {
        void paint(Color color);
    }

    public static class Brush implements Painter {
        public void paint(Color color) {
        }
    }
}
