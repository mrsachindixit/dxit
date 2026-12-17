package b;

// pm() and pp() do not override Outer's (private; package access in another package); pr() does.
public class Sub extends a.Outer {
    public void pm() {
    }

    public void pp() {
    }

    @Override
    protected void pr() {
    }
}
