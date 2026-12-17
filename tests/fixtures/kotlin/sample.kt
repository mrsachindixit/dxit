package demo

/**
 * Greets people.
 */
class Greeter<T>(val name: String) {
    val upper: String get() = name.uppercase()
    var count: Int = 0

    init {
        count = 1
    }

    constructor(name: String, n: Int) : this(name) {
        count = n
    }

    /**
     * Returns a greeting.
     */
    fun greet(prefix: String, vararg more: String): String = prefix

    fun greet(n: Int): String = name

    inner class Inner {
        fun run() {}
    }
}

/**
 * A named thing.
 */
interface Named {
    val name: String
    fun display(): String
}

/**
 * A point.
 */
data class Point(val x: Int, val y: Int)

/**
 * A color.
 */
enum class Color {
    RED,
    GREEN;

    fun label(): String = name
}

/**
 * A singleton.
 */
object Singleton {
    fun touch() {}
}

/**
 * A string alias.
 */
typealias Str = String

/**
 * A top-level function.
 */
fun top(value: Int): Int = value
