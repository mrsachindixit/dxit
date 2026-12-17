package fx;

public class Circle implements Shape, Comparable<Circle> {
    @Override
    public double area() {
        return 3.0;
    }

    @Override
    public int compareTo(Circle other) {
        return Double.compare(area(), other.area());
    }
}
