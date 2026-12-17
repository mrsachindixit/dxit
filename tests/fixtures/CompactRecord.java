record R(int x, int y) {
    R {
        if (x < 0) throw new IllegalArgumentException();
    }
}
