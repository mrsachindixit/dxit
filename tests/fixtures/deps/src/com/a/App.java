package com.a;

import com.b.Shape;
import com.b.Tool;
import com.c.*;
import java.io.File;
import java.util.List;
import java.util.Map;

public class App {
    Shape shape;
    Shape.Corner corner;
    Palette palette;
    Error error;
    App next;
    Helper helper;
    List<File> files;
    Map<String, String> names;
}
