package a;

public class Outer {
    private void pm() {
    }

    void pp() {
    }

    protected void pr() {
    }

    public void callPm() {
        this.pm();
    }

    public void callPp() {
        this.pp();
    }

    public void callPr() {
        this.pr();
    }
}

interface Marker {
}

enum Kind implements Marker {
    ONE
}
