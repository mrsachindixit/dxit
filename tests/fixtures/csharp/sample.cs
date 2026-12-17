using System;

namespace Demo
{
    /// <summary>Greets people.</summary>
    [Obsolete("use Greeter2")]
    public class Greeter<T> : Base, IThing
    {
        /// <summary>The name.</summary>
        public string Name { get; set; }

        private int _count;

        /// <summary>Creates a greeter.</summary>
        public Greeter(string name)
        {
            Name = name;
        }

        /// <summary>Returns a greeting.</summary>
        public string Greet(string prefix, params string[] more)
        {
            return prefix;
        }

        /// <summary>Returns a numbered greeting.</summary>
        public string Greet(string prefix, int n)
        {
            return prefix + n;
        }
    }

    /// <summary>A point.</summary>
    public struct Point
    {
        /// <summary>The x coordinate.</summary>
        public int X;
        public int Y;
    }

    /// <summary>A shape.</summary>
    public interface IShape
    {
        /// <summary>The area.</summary>
        double Area();
    }

    /// <summary>A color.</summary>
    public enum Color
    {
        /// <summary>Red.</summary>
        Red,
        Green = 2
    }

    /// <summary>A person.</summary>
    public record Person(string Name, int Age);

    /// <summary>Adds two numbers.</summary>
    public delegate int Adder(int a, int b);
}
