pub fn decimal(value: u32) -> String {
    itoa::Buffer::new().format(value).to_owned()
}

#[cfg(test)]
mod tests {
    #[test]
    fn formats_with_the_dependency() {
        assert_eq!(super::decimal(2026), "2026");
    }
}
