package demo;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class OneTest {
  @Test
  void one() {
    new One();
    assertEquals(1, One.one());
  }
}
