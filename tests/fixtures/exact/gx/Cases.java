package gx;

// Review cases for dx callers: an override chain, an interface default hidden by a superclass method,
// a generic interface reached through its erased bridge, an Object method, and a JDK interface.

class Base implements Runnable {
    public void m() {
    }

    @Override
    public void run() {
    }
}

class Mid extends Base {
    @Override
    public void m() {
    }
}

class Leaf extends Mid {
    @Override
    public void m() {
    }

    @Override
    public String toString() {
        return "leaf";
    }
}

interface D {
    default void d() {
    }
}

class Other {
    public void d() {
    }
}

class X extends Other implements D {
}

class Y implements D {
}

interface H<T> {
    void handle(T t);
}

class SH implements H<String> {
    @Override
    public void handle(String s) {
    }
}

public class Cases {
    void base(Base b) {
        b.m();
    }

    void mid(Mid x) {
        x.m();
    }

    void leaf(Leaf l) {
        l.m();
    }

    void defaults(X x, Y y) {
        x.d();
        y.d();
    }

    void generic(H<String> h, SH sh) {
        h.handle("a");
        sh.handle("b");
    }

    String text(Object o, Leaf l) {
        return o.toString() + l.toString();
    }
}
