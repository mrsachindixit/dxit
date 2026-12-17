package org.demo;

import java.util.List;
import static java.lang.Math.max;
import java.util.*;

/** Shapes; area is computed below. */
public class Shapes {
    private int count;

    public Shapes() {
        count = 0;
    }

    // area of a square
    public int area(int side) {
        return area(side, side);
    }

    public int area(int w, int h) {
        String label = "area";
        count = max(count, w * h);
        return w * h;
    }

    public List<Integer> sizes() {
        return new ArrayList<>();
    }
}
