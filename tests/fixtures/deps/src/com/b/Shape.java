package com.b;

public class Shape {
    public Shape copy() {
        return new Shape();
    }

    public static class Corner {
        Shape owner;
    }
}
