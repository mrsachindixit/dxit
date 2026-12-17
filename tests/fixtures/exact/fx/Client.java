package fx;

import java.util.List;

public class Client {
    static double total(Shape s) {
        s.describe();
        return s.area();
    }

    static double side(Square q) {
        q.describe();
        return q.area();
    }

    static String round(Circle c) {
        return c.describe();
    }

    void run(List<Shape> shapes) {
        shapes.forEach(s -> System.out.println(s.area()));
        shapes.stream().map(Shape::describe).count();
    }

    String number() {
        return Util.fmt(1);
    }

    String text() {
        return Util.fmt("a") + Util.fmt("b");
    }

    Shape unit() {
        return new Shape() {
            @Override
            public double area() {
                return 1.0;
            }
        };
    }

    static class Tile extends AbstractPolygon {
        @Override
        public double area() {
            return 2.0;
        }

        @Override
        public String describe() {
            return "tile";
        }
    }
}
