package fx;

public interface Shape {
    double area();

    default String describe() {
        return "shape";
    }
}
